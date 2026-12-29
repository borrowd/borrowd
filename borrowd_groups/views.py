from collections import namedtuple
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.signing import SignatureExpired, TimestampSigner
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, UpdateView, View
from django_filters.views import FilterView
from guardian.mixins import LoginRequiredMixin
from notifications.models import Notification

from borrowd.util import (
    BROWSABLE_BACK_TARGETS,
    BorrowdTemplateFinderMixin,
    resolve_back_url,
)
from borrowd_badges.services import award_local_activist_if_needed
from borrowd_items.models import (
    GROUP_LEAVE_BLOCKING_TRANSACTION_STATUSES,
    Transaction,
)
from borrowd_notifications.models import NotificationType
from borrowd_notifications.services import NotificationService
from borrowd_permissions.mixins import (
    CachedObjectMixin,
    LoginOr403PermissionMixin,
    LoginOr404PermissionMixin,
)
from borrowd_permissions.models import BorrowdGroupOLP
from borrowd_users.models import BorrowdUser, SearchTarget, SearchTerm
from borrowd_users.request import get_authenticated_user

from .exceptions import ModeratorRequiredException
from .filters import GroupFilter
from .forms import (
    DUPLICATE_GROUP_NAME_ERROR,
    GroupCreateForm,
    GroupUpdateForm,
)
from .models import BorrowdGroup, Membership, MembershipStatus

# `invite_code` is the group's invite code, or its name in links signed
# before groups had invite codes.
GroupInvite = namedtuple("GroupInvite", ["group_id", "invite_code"])


def get_members_data(group: BorrowdGroup) -> list[dict[str, Any]]:
    """
    Helper function to format membership data for display.
    Returns a list of dicts with member information.
    """
    memberships = Membership.objects.filter(
        group=group, status=MembershipStatus.ACTIVE
    ).select_related("user")
    members_data = []
    for membership in memberships:
        members_data.append(
            {
                "user_id": membership.user.pk,
                "membership_id": membership.pk,
                "full_name": membership.user.profile.full_name(),
                "profile_image": membership.user.profile.image,
                "role": _("Moderator") if membership.is_moderator else _("Member"),
            }
        )
    return members_data


def _active_group_member_ids(group: BorrowdGroup) -> Any:
    """
    Return user IDs of ACTIVE members in the group.
    """
    return Membership.objects.filter(
        group=group,
        status=MembershipStatus.ACTIVE,
    ).values_list("user_id", flat=True)


def _users_share_another_active_group(
    user1: BorrowdUser,
    user2: BorrowdUser,
    excluding_group: BorrowdGroup,
) -> bool:
    """
    Return True if both users are ACTIVE members of another group
    besides the one currently being left.
    """
    user1_group_ids = (
        Membership.objects.filter(
            user=user1,
            status=MembershipStatus.ACTIVE,
        )
        .exclude(group=excluding_group)
        .values_list("group_id", flat=True)
    )

    return Membership.objects.filter(
        user=user2,
        status=MembershipStatus.ACTIVE,
        group_id__in=user1_group_ids,
    ).exists()


def _blocking_group_transactions_for_user(
    user: BorrowdUser,
    group: BorrowdGroup,
) -> QuerySet[Transaction]:
    """
    Return transactions that should block the user from leaving the group.

    A transaction blocks leaving only when:
    - it is in a borrowed state, and
    - both parties are active members of this group, and
    - the two parties do not remain connected through another active group.
    """
    active_member_ids = list(_active_group_member_ids(group))

    candidate_transactions = Transaction.objects.filter(
        Q(party1=user) | Q(party2=user),
        status__in=GROUP_LEAVE_BLOCKING_TRANSACTION_STATUSES,
        party1__in=active_member_ids,
        party2__in=active_member_ids,
    ).select_related("party1", "party2")

    blocking_transactions: list[Transaction] = []

    # ruff error fixed: F402 Import `transaction` from line 25 shadowed by loop variable

    for candidate_transaction in candidate_transactions:
        if candidate_transaction.party1 == user:
            other_party = candidate_transaction.party2
        else:
            other_party = candidate_transaction.party1

        if not _users_share_another_active_group(
            user1=user,
            user2=other_party,
            excluding_group=group,
        ):
            blocking_transactions.append(candidate_transaction)

    blocking_transaction_ids = [transaction.pk for transaction in blocking_transactions]

    return Transaction.objects.filter(pk__in=blocking_transaction_ids)


def user_has_active_transactions_in_group(
    user: BorrowdUser, group: BorrowdGroup
) -> bool:
    """
    Return True if the user is involved in any blocking transaction
    for the given group.
    """
    return _blocking_group_transactions_for_user(user, group).exists()


def user_has_active_borrows_in_group(user: BorrowdUser, group: BorrowdGroup) -> bool:
    """
    Return True if the user is currently the borrower (party2)
    in any blocking transaction for the given group.
    """
    return (
        _blocking_group_transactions_for_user(user, group).filter(party2=user).exists()
    )


def user_has_active_lends_in_group(user: BorrowdUser, group: BorrowdGroup) -> bool:
    """
    Return True if the user is currently the lender (party1)
    in any blocking transaction for the given group.
    """
    return (
        _blocking_group_transactions_for_user(user, group).filter(party1=user).exists()
    )


class InviteSigner:
    """
    Static class to handle signing and unsigning of group invites.

    Uses Django's built-in signing library to create a timestamped
    signature of the group ID and invite code; this wrapper class just
    adds some default settings. The code, not the name, is signed so
    renaming a group doesn't break its links, and a moderator can
    invalidate them all by resetting the code.

    Signing / encrypting / securely obfuscating invite links is in
    line with Borrowd's core value of Trust: since Groups should be
    hidden without explicit invitation, this approach prevents
    enumeration attacks on Group names and IDs.
    """

    _signer = TimestampSigner(sep="+")

    @staticmethod
    def sign_invite(group_id: int, invite_code: str) -> str:
        return InviteSigner._signer.sign_object(obj=(group_id, invite_code))

    @staticmethod
    def unsign_invite(signed: str, max_age: int = 60 * 60 * 24 * 7) -> GroupInvite:
        # expiry: int = settings.BORROWD_GROUP_INVITE_EXPIRY_SECONDS or max_age
        # decoded = InviteSigner._signer.unsign_object(signed, max_age=expiry)
        decoded = InviteSigner._signer.unsign_object(signed)
        return GroupInvite(*decoded)


def build_join_url(request: HttpRequest, group: BorrowdGroup) -> str:
    """
    Absolute URL of the invite link for `group`, as shown on the invite
    page and encoded in the printable poster's QR code.
    """
    encoded: str = InviteSigner.sign_invite(group.pk, group.invite_code)
    return request.build_absolute_uri(
        reverse("borrowd_groups:group-join", kwargs={"encoded": encoded})
    )


class GroupCreateView(
    LoginRequiredMixin,
    BorrowdTemplateFinderMixin,
    CreateView[BorrowdGroup, GroupCreateForm],
):
    model = BorrowdGroup
    form_class = GroupCreateForm

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["user"] = get_authenticated_user(self.request)
        return kwargs

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["back_url"] = resolve_back_url(
            self.request,
            fallback_url=reverse("borrowd_groups:group-list"),
            allowed_url_names=BROWSABLE_BACK_TARGETS,
        )
        return context

    def form_valid(self, form: GroupCreateForm) -> HttpResponse:
        if self.request.user.is_authenticated:
            form.instance.created_by_id = form.instance.updated_by_id = (
                self.request.user.pk
            )

        response = super().form_valid(form)
        NotificationService.send_add_profile_photo_nudge_if_needed(form.instance)
        award_local_activist_if_needed(get_authenticated_user(self.request))
        return response

    def form_invalid(self, form: GroupCreateForm) -> HttpResponse:
        name_errors: list[str] = [str(error) for error in form.errors.get("name", [])]
        if str(DUPLICATE_GROUP_NAME_ERROR) in name_errors:
            messages.error(self.request, DUPLICATE_GROUP_NAME_ERROR)

        return super().form_invalid(form)

    def get_success_url(self) -> str:
        if self.object is None:
            return reverse("borrowd_groups:group-list")
        return reverse("borrowd_groups:group-detail", args=[self.object.pk])


# No typing for django_guardian, so mypy doesn't like us subclassing.
class GroupDetailView(
    LoginOr403PermissionMixin,
    BorrowdTemplateFinderMixin,
    DetailView[BorrowdGroup],
):
    model = BorrowdGroup
    permission_required = BorrowdGroupOLP.VIEW

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)

        group: BorrowdGroup = self.object

        context["members_data"] = get_members_data(group)

        if self.request.user.is_authenticated:
            user: BorrowdUser = self.request.user

            context["is_moderator"] = Membership.objects.filter(
                user=user,
                group=group,
                is_moderator=True,
                status=MembershipStatus.ACTIVE,
            ).exists()
            # Flags used to decide which leave-group modal to open.
            context["show_leave_group_button"] = True
            context["leave_group_is_moderator"] = context["is_moderator"]
            context["leave_group_has_active_borrows"] = (
                user_has_active_borrows_in_group(user, group)
            )
            context["leave_group_has_active_lends"] = user_has_active_lends_in_group(
                user, group
            )
            context["leave_group_requires_approval_to_rejoin"] = (
                group.membership_requires_approval
            )
            context["can_share_invite_link"] = group.can_share_invite_link(user)

            # 255: Show pending members to moderators only
            if context["is_moderator"]:
                context["pending_members"] = Membership.objects.filter(
                    group=group, status=MembershipStatus.PENDING
                ).select_related("user")

        return context


class InviteLinkSharerMixin(CachedObjectMixin[BorrowdGroup]):
    """404 unless the user may share the group's invite link; see
    `BorrowdGroup.can_share_invite_link`."""

    request: HttpRequest

    def get_object(
        self, queryset: QuerySet[BorrowdGroup] | None = None
    ) -> BorrowdGroup:
        group = super().get_object(queryset)
        if not group.can_share_invite_link(get_authenticated_user(self.request)):
            raise Http404
        return group


class GroupInviteView(
    LoginOr404PermissionMixin,
    InviteLinkSharerMixin,
    DetailView[BorrowdGroup],
):
    model = BorrowdGroup
    permission_required = BorrowdGroupOLP.VIEW
    template_name = "groups/group_invite.html"

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["join_url"] = build_join_url(self.request, self.object)
        context["can_reset_invite_link"] = get_authenticated_user(
            self.request
        ).has_perm(BorrowdGroupOLP.EDIT, self.object)
        return context


class ResetInviteLinkView(
    LoginOr404PermissionMixin,
    CachedObjectMixin[BorrowdGroup],
    View,
):
    """
    Moderators replace the group's invite code, so every existing invite
    link and printed poster stops working.
    """

    model = BorrowdGroup
    permission_required = BorrowdGroupOLP.EDIT
    http_method_names = ["post"]

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        group = self.get_object()
        group.reset_invite_code(by=get_authenticated_user(request))
        messages.success(
            request,
            _("Invite link reset. Old links and printed posters no longer work."),
        )
        return redirect("borrowd_groups:group-invite", pk=group.pk)


class GroupPosterView(
    LoginOr404PermissionMixin,
    InviteLinkSharerMixin,
    DetailView[BorrowdGroup],
):
    """
    Print-ready Letter poster inviting people to join the group.

    Visible to exactly the users who can see the invite link.
    """

    model = BorrowdGroup
    permission_required = BorrowdGroupOLP.VIEW
    template_name = "groups/group_poster.html"

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["join_url"] = build_join_url(self.request, self.object)
        return context


class GroupJoinView(LoginRequiredMixin, View):
    """
    View to handle group join requests via invite link.

    First validates the token in the invite link, redirecting to a
    descriptive error page if neccessary.

    Logged-out visitors get a landing page introducing Borrow'd and the
    group, with links to sign up or log in that bring them back here.

    On GET, displays basic information about the Group and a button
    to confirm joining.

    Then on POST, actions the joining of the user into the Group and
    displays a confirmation.
    """

    def dispatch(
        self, request: HttpRequest, encoded: str, *args: Any, **kwargs: str
    ) -> HttpResponseBase:
        if not request.user.is_authenticated:
            join_path = request.get_full_path()
            if request.method in ("GET", "HEAD"):
                response = self._render_landing_page(request, encoded, join_path)
                # Invite links are for the people they're shared with, so keep
                # the group's details out of search results if one goes public.
                response["X-Robots-Tag"] = "noindex"
                return response

            request.session["post_onboarding_redirect"] = join_path
            login_url = reverse("account_login")
            query = urlencode({"next": join_path})
            return redirect(f"{login_url}?{query}")

        # guardian's LoginRequiredMixin.dispatch is unannotated upstream.
        return super().dispatch(request, encoded=encoded, *args, **kwargs)  # type: ignore[no-untyped-call,no-any-return]

    def _render_landing_page(
        self, request: HttpRequest, encoded: str, join_path: str
    ) -> HttpResponse:
        """
        Introduces Borrow'd and the inviting group to a logged-out visitor,
        with links to sign up or log in that return them to this join page.
        Shows only group-level details, never its members.
        """
        val_res = self._resolve_invite(request, encoded)
        if isinstance(val_res, HttpResponse):
            return val_res

        # Only a working link is worth returning to after onboarding.
        request.session["post_onboarding_redirect"] = join_path

        query = urlencode({"next": join_path})
        context = {
            "group": val_res,
            "signup_url": f"{reverse('account_signup')}?{query}",
            "login_url": f"{reverse('account_login')}?{query}",
        }
        return render(request, "groups/group_join_landing.html", context)

    def _resolve_invite(
        self, request: HttpRequest, encoded: str
    ) -> BorrowdGroup | HttpResponse:
        """
        Returns the group the invite token is for, or the error page if
        the token is expired, malformed, or no longer the group's current
        invite, or if the group has been deleted.
        """
        group_invite: GroupInvite
        err: str = ""

        try:
            group_invite = InviteSigner.unsign_invite(encoded)
        except SignatureExpired:
            err = "expired"
        except (TypeError, Exception):
            # Don't reveal any info about malformed tokens
            err = "invalid"

        if err:
            context = {"error_type": err}
            return render(request, "groups/group_join_error.html", context, status=400)

        # Check the group exists and the link carries its current code.
        # Links signed before groups had invite codes carry the group name
        # instead; they keep working until a moderator first resets the link.
        group: BorrowdGroup | None
        try:
            group = BorrowdGroup.objects.filter(
                pk=group_invite.group_id, deleted_at__isnull=True
            ).first()
        except ValueError:
            group = None
        if group is None or not (
            group_invite.invite_code == group.invite_code
            or (
                group.invite_code_reset_at is None
                and group_invite.invite_code == group.name
            )
        ):
            # Don't reveal any info about Group lookup
            context = {"error_type": "invalid"}
            return render(request, "groups/group_join_error.html", context, status=400)

        return group

    def _validate_invite(
        self, request: HttpRequest, encoded: str
    ) -> BorrowdGroup | HttpResponse:
        """
        Validates the invite token and the user's eligibility to join,
        returning either the relevant BorrowdGroup if validation passes,
        or an HttpResponse with the appropriate action if it fails.
        """
        val_res = self._resolve_invite(request, encoded)
        if isinstance(val_res, HttpResponse):
            return val_res
        group: BorrowdGroup = val_res

        # Check if the user already has a membership record
        existing_membership = Membership.objects.filter(
            user=get_authenticated_user(self.request), group=group
        ).first()
        if existing_membership:
            if existing_membership.status == MembershipStatus.PENDING:
                messages.warning(request, _("Your request is still pending."))
                return redirect("borrowd_groups:group-list")
            if existing_membership.status == MembershipStatus.ACTIVE:
                messages.info(request, _("You are already a member of this group."))
                return redirect("borrowd_groups:group-detail", pk=group.pk)

            blocked_messages = {
                MembershipStatus.SUSPENDED: _(
                    "You cannot join this group while membership is suspended."
                ),
                MembershipStatus.BANNED: _(
                    "You cannot join this group while membership is banned."
                ),
                MembershipStatus.ENDED: _(
                    "You cannot join this group while membership is ended."
                ),
            }
            messages.error(
                request, blocked_messages[MembershipStatus(existing_membership.status)]
            )
            return redirect("borrowd_groups:group-list")

        return group

    def get(
        self, request: HttpRequest, encoded: str, *args: Any, **kwargs: str
    ) -> HttpResponse:
        val_res: BorrowdGroup | HttpResponse = self._validate_invite(request, encoded)
        if isinstance(val_res, HttpResponse):
            return val_res

        group: BorrowdGroup = val_res

        context = {
            "object": group,
            "group": group,
            "members_data": get_members_data(group),
        }
        return render(request, "groups/group_join.html", context)

    def post(
        self, request: HttpRequest, encoded: str, *args: Any, **kwargs: str
    ) -> HttpResponse:
        val_res: BorrowdGroup | HttpResponse = self._validate_invite(request, encoded)
        if isinstance(val_res, HttpResponse):
            return val_res

        group: BorrowdGroup = val_res
        user = get_authenticated_user(request)

        membership = group.add_user(user)
        NotificationService.send_add_item_nudge_if_needed(user, group)
        if membership.status == MembershipStatus.PENDING:
            messages.info(
                request, _("Your request is pending approval by a moderator.")
            )
            return redirect("borrowd_groups:group-list")
        else:
            messages.success(
                request, _("Thanks for joining %(group)s!") % {"group": group.name}
            )

        # Send new members to item search to browse what's shared with them
        return redirect("item-list")


def get_memberships_with_pending_actions(memberships: list[Membership]) -> set[int]:
    """
    Given a list of Membership objects, returns the set of group IDs for which
    the membership is held by a moderator and there are pending membership
    approval requests.

    Only groups where the user is a moderator are considered, and only groups
    that actually have at least one PENDING membership are returned.
    """
    moderator_group_ids = [m.group_id for m in memberships if m.is_moderator]
    if not moderator_group_ids:
        return set()
    return set(
        Membership.objects.filter(
            group_id__in=moderator_group_ids,
            status=MembershipStatus.PENDING,
        ).values_list("group_id", flat=True)
    )


# django-filter is untyped (see the django_filters note in mypy.ini), so
# subclassing FilterView trips strict mode's "subclass of Any" check.
class GroupListView(LoginRequiredMixin, FilterView):  # type: ignore[misc]
    template_name = "groups/group_list.html"
    model = Membership
    filterset_class = GroupFilter

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        term = request.GET.get("search")
        if term is not None:
            SearchTerm.record_search(
                user=get_authenticated_user(request),
                target=SearchTarget.GROUPS,
                term=term,
            )
        # super() is FilterView.get, which is Any (see the django_filters note
        # in mypy.ini); annotating pins it to the real return type.
        response: HttpResponse = super().get(request, *args, **kwargs)
        return response

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context: dict[str, Any] = super().get_context_data(**kwargs)

        memberships = list(context.get("object_list", []))
        pending_action_group_ids = get_memberships_with_pending_actions(memberships)

        for membership in memberships:
            membership.has_pending_actions = (
                membership.is_moderator
                and membership.group_id in pending_action_group_ids
            )
            membership.group_needs_moderator = (
                getattr(membership, "active_members_count", 0) > 0
                and getattr(membership, "active_moderators_count", 0) == 0
            )

        scope = self.request.GET.get("scope")
        if scope not in {"all", "manage"}:
            # Legacy ?moderator_only=true, kept working by mapping onto scope.
            scope = (
                "manage" if self.request.GET.get("moderator_only") == "true" else "all"
            )

        if scope == "manage":
            scoped_memberships = [m for m in memberships if m.is_moderator]
        else:
            scoped_memberships = memberships

        # Memberships with a chip (pending actions to review, or needing a
        # moderator) sort first, then other active memberships, then pending
        # membership requests.
        def _sort_bucket(membership: Any) -> int:
            if membership.status == MembershipStatus.PENDING:
                return 2
            if membership.has_pending_actions or membership.group_needs_moderator:
                return 0
            return 1

        context["object_list"] = sorted(scoped_memberships, key=_sort_bucket)
        context["active_scope"] = scope

        base_url = reverse("borrowd_groups:group-list")
        context["scope_segments"] = [
            {
                "label": _("All"),
                "url": f"{base_url}?scope=all",
                "count": len(memberships),
                "selected": scope == "all",
            },
            {
                "label": _("You manage"),
                "url": f"{base_url}?scope=manage",
                "count": sum(1 for m in memberships if m.is_moderator),
                "selected": scope == "manage",
            },
        ]
        return context


class GroupUpdateView(
    LoginOr404PermissionMixin,
    BorrowdTemplateFinderMixin,
    UpdateView[BorrowdGroup, GroupUpdateForm],
):
    model = BorrowdGroup
    permission_required = BorrowdGroupOLP.EDIT
    form_class = GroupUpdateForm

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["user"] = get_authenticated_user(self.request)
        return kwargs

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        fallback_url = (
            reverse("borrowd_groups:group-detail", args=[self.object.pk])
            if self.object is not None
            else reverse("borrowd_groups:group-list")
        )
        context["back_url"] = resolve_back_url(
            self.request,
            fallback_url=fallback_url,
            allowed_url_names=BROWSABLE_BACK_TARGETS,
        )
        return context

    def form_valid(self, form: GroupUpdateForm) -> HttpResponse:
        if self.request.user.is_authenticated:
            form.instance.updated_by_id = self.request.user.pk
        return super().form_valid(form)

    def form_invalid(self, form: GroupUpdateForm) -> HttpResponse:
        name_errors: list[str] = [str(error) for error in form.errors.get("name", [])]
        if str(DUPLICATE_GROUP_NAME_ERROR) in name_errors:
            messages.error(self.request, DUPLICATE_GROUP_NAME_ERROR)

        return super().form_invalid(form)

    def get_success_url(self) -> str:
        if self.object is None:
            return reverse("borrowd_groups:group-list")
        return reverse("borrowd_groups:group-detail", args=[self.object.pk])


class RemoveMemberView(LoginRequiredMixin, View):
    """
    View to handle removing a member from a group.
    Only moderators can remove members.
    """

    def post(
        self, request: HttpRequest, pk: int, user_id: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        # Get the group
        try:
            group = BorrowdGroup.objects.get(pk=pk)
        except BorrowdGroup.DoesNotExist:
            messages.error(request, _("Group not found."))
            return redirect("borrowd_groups:group-list")

        actor = get_authenticated_user(request)

        # Check if the requesting user is a moderator
        is_moderator = Membership.objects.filter(
            user=actor, group=group, is_moderator=True
        ).exists()

        if not is_moderator:
            messages.error(request, _("You do not have permission to remove members."))
            return redirect("borrowd_groups:group-detail", pk=pk)

        # Get the membership to remove
        try:
            membership = Membership.objects.get(user_id=user_id, group=group)
        except Membership.DoesNotExist:
            messages.error(request, _("Member not found in this group."))
            return redirect("borrowd_groups:group-detail", pk=pk)

        # Prevent removing yourself
        if membership.user == request.user:
            messages.error(request, _("You cannot remove yourself from the group."))
            return redirect("borrowd_groups:group-detail", pk=pk)

        # Remove the member using the model method, which also removes the
        # user from the underlying Django auth Group (perms_group), revoking
        # their inherited object-level permissions on other members' items.
        member_name = membership.user.profile.full_name()
        try:
            group.remove_user(membership.user, removed_by=actor)
        except ModeratorRequiredException:
            messages.error(
                request,
                _(
                    "Cannot remove %(member)s: they are the last moderator of this group."
                )
                % {"member": member_name},
            )
            return redirect("borrowd_groups:group-detail", pk=pk)
        messages.success(
            request,
            _("%(member)s has been removed from the group.") % {"member": member_name},
        )

        return redirect("borrowd_groups:group-detail", pk=pk)


# 255: Handles approving pending members, which is just changing their status to active. Only moderators can approve.
class ApproveMemberView(LoginRequiredMixin, View):
    def post(
        self, request: HttpRequest, membership_id: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        membership = get_object_or_404(
            Membership, id=membership_id, status=MembershipStatus.PENDING
        )

        # Only moderators can approve
        if not Membership.objects.filter(
            user=get_authenticated_user(request),
            group=membership.group,
            is_moderator=True,
            status=MembershipStatus.ACTIVE,
        ).exists():
            raise PermissionDenied

        membership.status = MembershipStatus.ACTIVE
        membership.save(update_fields=["status"])

        messages.success(request, _("Request approved."))
        return redirect("borrowd_groups:group-detail", pk=membership.group.pk)


# 255:  handles denial of membership requests by moderator
class DenyMemberView(LoginRequiredMixin, View):
    def post(
        self, request: HttpRequest, membership_id: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        membership = get_object_or_404(
            Membership, id=membership_id, status=MembershipStatus.PENDING
        )  # 404 if not found or not pending

        # Only moderators can deny
        if not Membership.objects.filter(
            user=get_authenticated_user(request),
            group=membership.group,
            is_moderator=True,
            status=MembershipStatus.ACTIVE,
        ).exists():
            raise PermissionDenied

        membership.delete()
        messages.info(request, _("Request denied."))
        return redirect("borrowd_groups:group-detail", pk=membership.group.pk)


class CancelMembershipRequestView(LoginRequiredMixin, View):
    """
    Allows a user to cancel their own PENDING request to join a group.

    A PENDING membership grants no group permissions (see
    refresh_permissions_on_membership_update), so the requester can't reach
    GroupDetailView / LeaveGroupView to back out -- this is their only way
    to withdraw a request awaiting moderator approval.
    """

    def post(
        self, request: HttpRequest, pk: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        group = get_object_or_404(BorrowdGroup, pk=pk)
        user = get_authenticated_user(request)

        membership = Membership.objects.filter(
            user=user, group=group, status=MembershipStatus.PENDING
        ).first()

        if membership is None:
            messages.error(
                request, _("You don't have a pending request for this group.")
            )
            return redirect("borrowd_groups:group-list")

        membership.delete()
        messages.success(request, _("Your request has been cancelled."))
        return redirect("borrowd_groups:group-list")


class LeaveGroupView(LoginRequiredMixin, View):
    """
    Allow a group member to leave a group.
    Currently, users with active transactions cannot leave.
    """

    def post(
        self, request: HttpRequest, pk: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        group = get_object_or_404(BorrowdGroup, pk=pk)
        user = get_authenticated_user(request)

        membership = Membership.objects.filter(
            user=user,
            group=group,
            status=MembershipStatus.ACTIVE,
        ).first()

        if membership is None:
            messages.error(request, _("You are not a member of this group."))
            return redirect("borrowd_groups:group-detail", pk=pk)

        # Members with blocking borrowed-item transactions must stay in
        # the group until those transactions are resolved.
        if user_has_active_transactions_in_group(user, group):
            messages.error(
                request,
                _(
                    "You must first confirm the return of any borrowed items before leaving this group."
                ),
            )
            return redirect("borrowd_groups:group-detail", pk=pk)

        # Allow moderators to leave through this flow, even if they are the
        # last moderator. Groups without moderators are allowed for now; later
        # iterations will handle moderator handoff and member notifications.
        group.remove_user(user, bypass_last_moderator_check=True)

        # If the group no longer has any active members, delete it.
        # This is a temporary fallback until archive / soft-delete exists.
        remaining_active_members = Membership.objects.filter(
            group=group,
            status=MembershipStatus.ACTIVE,
        ).exists()

        if not remaining_active_members:
            group.delete()

        messages.success(request, _("You left %(group)s.") % {"group": group.name})
        return redirect("borrowd_groups:group-list")


class BecomeModeratorView(LoginRequiredMixin, View):
    """
    Allow first active member to claim moderator role.
    """

    def post(
        self, request: HttpRequest, pk: int
    ) -> HttpResponsePermanentRedirect | HttpResponseRedirect:
        user = get_authenticated_user(request)

        with transaction.atomic():
            # Lock group row. This prevents race condition (two users clicking)
            group = get_object_or_404(BorrowdGroup.objects.select_for_update(), pk=pk)

            membership = get_object_or_404(
                Membership,
                user=user,
                group=group,
                status=MembershipStatus.ACTIVE,
            )

            # If someone already became moderator -> exit
            already_has_moderator = Membership.objects.filter(
                group=group,
                is_moderator=True,
                status=MembershipStatus.ACTIVE,
            ).exists()

            if already_has_moderator or not group.needs_moderator:
                messages.info(request, _("This group already has a moderator."))
                return redirect("borrowd_groups:group-detail", pk=group.pk)

            # Assign moderator
            membership.is_moderator = True
            membership.save(update_fields=["is_moderator"])

            # Clear notifications for ALL users
            group_content_type = ContentType.objects.get_for_model(BorrowdGroup)

            Notification.objects.filter(
                verb=NotificationType.GROUP_NEEDS_MODERATOR.value,
                target_content_type=group_content_type,
                target_object_id=group.pk,
            ).update(unread=False)

        messages.success(request, _("You’re now a moderator"))
        return redirect("borrowd_groups:group-detail", pk=group.pk)

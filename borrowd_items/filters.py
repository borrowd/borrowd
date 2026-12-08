from typing import Any

from django.db.models import Q, QuerySet
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from django_filters import CharFilter, FilterSet, ModelMultipleChoiceFilter
from guardian.shortcuts import get_objects_for_user

from borrowd_groups.models import BorrowdGroup, MembershipStatus
from borrowd_permissions.models import ItemOLP
from borrowd_users.request import get_authenticated_user

from .models import Item, ItemCategory


def _groups_queryset(request: HttpRequest | None) -> QuerySet[BorrowdGroup]:
    """Only the groups the viewing user actually belongs to -- an item can
    only be shared through a group its owner is active in, so any other
    group would never narrow the results."""
    if request is None:
        return BorrowdGroup.objects.none()
    return BorrowdGroup.objects.filter(
        membership__user=get_authenticated_user(request),
        membership__status=MembershipStatus.ACTIVE,
    ).distinct()


# django-filter is untyped (see the django_filters note in mypy.ini), so
# subclassing it trips strict mode's "subclass of Any" check.
class ItemFilter(FilterSet):  # type: ignore[misc]
    search = CharFilter(label=_("Search"), method="filter_by_search")
    categories = ModelMultipleChoiceFilter(
        field_name="categories",
        queryset=ItemCategory.objects.all(),
        method="filter_by_categories",
        label=_("Categories"),
    )
    groups = ModelMultipleChoiceFilter(
        field_name="shared_with_groups",
        queryset=_groups_queryset,
        method="filter_by_groups",
        label=_("Groups"),
    )

    def filter_by_search(
        self, queryset: QuerySet[Item], name: str, value: Any
    ) -> QuerySet[Item]:
        if not value:
            return queryset
        return queryset.filter(
            Q(name__icontains=value) | Q(description__icontains=value)
        )

    def filter_by_categories(
        self, queryset: QuerySet[Item], name: str, value: Any
    ) -> QuerySet[Item]:
        """
        Filter items by selected categories.

        Items can have multiple categories assigned.
        When filtering by multiple categories, we show items that match ANY
        of the selected categories, not all of them.

        The `distinct()` call removes items with multiple selected categories
        For example, if a user selects both "Electronics" and "Tools" categories,
        and a "Cordless Drill" item has both categories assigned,
        that item would appear twice in the results without distinct().
        """
        if not value:
            return queryset
        return queryset.filter(categories__in=value).distinct()

    def filter_by_groups(
        self, queryset: QuerySet[Item], name: str, value: Any
    ) -> QuerySet[Item]:
        """
        Filter items by selected groups.

        An item matches a selected group only when its owner is an active
        member of that same group, and either the item is explicitly shared
        with it or the owner shares with all of their groups
        (share_with_all_groups) -- mirroring Item.groups_allowed_to_view()'s
        own visibility rule. As with categories, multiple selections are
        OR'd together; each group is checked separately so an owner's
        active membership in one selected group can't justify a match
        through a different, stale shared_with_groups entry.
        """
        if not value:
            return queryset
        match = Q()
        for group in value:
            owner_active_in_group = Q(
                owner__membership__group_id=group.pk,
                owner__membership__status=MembershipStatus.ACTIVE,
            )
            match |= owner_active_in_group & (
                Q(shared_with_groups=group.pk) | Q(share_with_all_groups=True)
            )
        return queryset.filter(match).distinct()

    @property
    def qs(self) -> QuerySet[Item]:
        """
        Override the qs property to filter the queryset based on user
        permissions.

        The overall structure of this method mirrors the caching
        mechanism of the original that we're overriding here. The
        main magic is using `django-guardian`'s `get_objects_for_user`
        shortcut to filter the queryset based on the user's
        permissions.

        It's possible we could have achieved the same outcome by
        setting the `queryset` attribute, but it was less clear
        when this is accessed & updated; the `qs` property seemed
        closer to a "public API".
        """
        if not hasattr(self, "_qs"):
            qs: QuerySet[Item] = (
                get_objects_for_user(
                    get_authenticated_user(self.request),
                    ItemOLP.VIEW,
                    klass=Item,
                    with_superuser=False,
                )
                .filter(deleted_at__isnull=True)
                .exclude(owner=get_authenticated_user(self.request))
            )
            if self.is_bound:
                # ensure form validation before filtering
                self.errors
                qs = self.filter_queryset(qs)
            # Stable ordering keeps page boundaries deterministic; pk breaks created_at ties.
            self._qs = qs.order_by("-created_at", "-pk")
        return self._qs

    class Meta:
        model = Item
        fields = ["categories", "search", "groups"]

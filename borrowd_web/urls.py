from django.urls import path

from . import views
from .views import (
    onboarding_complete,
    onboarding_step1,
    onboarding_step2,
    onboarding_step3,
    onboarding_step4,
)

urlpatterns = [
    path("", views.index, name="index"),
    path("faq/", views.faq, name="faq"),
    path("onboarding/1/", onboarding_step1, name="onboarding_step1"),
    path("onboarding/2/", onboarding_step2, name="onboarding_step2"),
    path("onboarding/3/", onboarding_step3, name="onboarding_step3"),
    path("onboarding/4/", onboarding_step4, name="onboarding_step4"),
    path("onboarding/complete/", onboarding_complete, name="onboarding_complete"),
]

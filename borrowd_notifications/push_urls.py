from django.urls import path

from .push_views import (
    register_device,
    subscribe_push,
    unregister_device,
    unsubscribe_push,
    vapid_public_key,
)

urlpatterns = [
    path("subscribe/", subscribe_push, name="push-subscribe"),
    path("unsubscribe/", unsubscribe_push, name="push-unsubscribe"),
    path("vapid-public-key/", vapid_public_key, name="push-vapid-key"),
    path("devices/register/", register_device, name="push-device-register"),
    path("devices/unregister/", unregister_device, name="push-device-unregister"),
]

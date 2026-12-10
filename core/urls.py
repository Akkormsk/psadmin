from django.urls import path
from . import views, assistant_center

urlpatterns = [
    path("", views.index, name="index"),
    path("data/", views.data, name="data"),
    path("assistant/settings/", assistant_center.center, name="assistant_center"),
    path("account/", views.account, name="account"),
    path("account/avatar/", views.avatar, name="account_avatar"),
    path("account/background/", views.background, name="account_background"),
    path("users/<int:user_id>/avatar/", views.user_avatar, name="user_avatar"),
]

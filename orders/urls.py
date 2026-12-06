from django.urls import path

from . import views

app_name = "orders"

urlpatterns = [
    path("", views.page, name="home"),
    path("preview/", views.preview, name="preview"),
    path("save/", views.save, name="create"),
    path("<int:pk>/", views.page, name="detail"),
    path("<int:pk>/save/", views.save, name="save"),
    path("<int:pk>/copy/", views.copy, name="copy"),
    path("<int:pk>/delete/", views.delete, name="delete"),
]

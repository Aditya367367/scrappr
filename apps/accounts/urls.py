from django.urls import path

from . import views

app_name = "accounts"
urlpatterns = [
    path("", views.settings_view, name="settings"),
    path("delete/", views.delete_account_view, name="delete"),
]

from django.urls import path

from . import views

app_name = "legal"
urlpatterns = [
    path("terms/", views.terms, name="terms"),
    path("privacy/", views.privacy, name="privacy"),
    path("acceptable-use/", views.aup, name="aup"),
    path("data-removal/", views.data_removal, name="data_removal"),
]

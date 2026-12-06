from django.urls import path

from . import views

app_name = "dashboard"
urlpatterns = [
    path("", views.home, name="home"),
    path("jobs-table/", views.jobs_table, name="jobs_table"),
]

from django.urls import path

from . import views

app_name = "scraping"
urlpatterns = [
    path("", views.job_list, name="job_list"),
    path("new/", views.new_scrape, name="new"),
    path("new/fields/", views.scrape_fields, name="fields"),
    path("<int:pk>/", views.job_detail, name="job_detail"),
    path("<int:pk>/progress/", views.job_progress, name="job_progress"),
    path("<int:pk>/results/", views.job_results, name="job_results"),
    path("<int:pk>/export/<str:fmt>/", views.job_export, name="job_export"),
    path("<int:pk>/rerun/", views.job_rerun, name="job_rerun"),
    path("<int:pk>/delete/", views.job_delete, name="job_delete"),
    path("schedules/", views.schedule_list, name="schedules"),
    path("schedules/<int:pk>/toggle/", views.schedule_toggle, name="schedule_toggle"),
    path("schedules/<int:pk>/delete/", views.schedule_delete, name="schedule_delete"),
    path("search/", views.unified_search, name="unified_search"),
    path("search/<int:pk>/", views.search_detail, name="search_detail"),
    path("search/<int:pk>/progress/", views.search_progress, name="search_progress"),
    path("search/<int:pk>/results/", views.search_results, name="search_results"),
    path("search/<int:pk>/export/<str:fmt>/", views.search_export, name="search_export"),
]

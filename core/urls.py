from django.contrib.auth import views as auth_views
from django.urls import path

from . import views_api, views_ops, views_public, views_staff

urlpatterns = [
    path("healthz/", views_ops.healthz, name="healthz"),
    path("", views_staff.dashboard, name="dashboard"),
    path("signup/", views_staff.signup, name="signup"),
    path("login/", views_staff.ThrottledLoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("requests/new/", views_staff.request_new, name="request_new"),
    path("requests/draft/", views_staff.draft, name="request_draft"),
    path("requests/<uuid:pk>/", views_staff.request_detail, name="request_detail"),
    path("requests/<uuid:pk>/action/", views_staff.request_action, name="request_action"),
    path("requests/<uuid:pk>/zip/", views_staff.request_zip, name="request_zip"),
    path("requests/<uuid:pk>/items/<int:item_id>/review/", views_staff.item_review, name="item_review"),
    path("requests/<uuid:pk>/files/<int:sub_id>/", views_staff.submission_file, name="submission_file"),
    path("review/", views_staff.review_queue, name="review_queue"),
    path("settings/", views_staff.settings_view, name="settings"),
    path("r/<str:token>/", views_public.home, name="r_home"),
    path("r/<str:token>/i/<int:item_id>/", views_public.item, name="r_item"),
    path("api/v1/requests/", views_api.requests_collection, name="api_create"),
    path("api/v1/drafts/", views_api.draft, name="api_draft"),
    path("api/v1/requests/<uuid:pk>/", views_api.detail, name="api_detail"),
    path("api/v1/requests/<uuid:pk>/cancel/", views_api.cancel, name="api_cancel"),
    path("api/v1/requests/<uuid:pk>/remind/", views_api.remind, name="api_remind"),
    path("api/v1/requests/<uuid:pk>/files/<int:sub_id>/", views_api.file, name="api_file"),
]

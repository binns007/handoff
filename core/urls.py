from django.contrib.auth import views as auth_views
from django.urls import path

from . import views_api, views_public, views_staff

urlpatterns = [
    path("", views_staff.dashboard, name="dashboard"),
    path("signup/", views_staff.signup, name="signup"),
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("requests/new/", views_staff.request_new, name="request_new"),
    path("requests/<uuid:pk>/", views_staff.request_detail, name="request_detail"),
    path("requests/<uuid:pk>/action/", views_staff.request_action, name="request_action"),
    path("requests/<uuid:pk>/zip/", views_staff.request_zip, name="request_zip"),
    path("requests/<uuid:pk>/items/<int:item_id>/review/", views_staff.item_review, name="item_review"),
    path("requests/<uuid:pk>/files/<int:sub_id>/", views_staff.submission_file, name="submission_file"),
    path("review/", views_staff.review_queue, name="review_queue"),
    path("settings/", views_staff.settings_view, name="settings"),
    path("r/<str:token>/", views_public.home, name="r_home"),
    path("r/<str:token>/i/<int:item_id>/", views_public.item, name="r_item"),
    path("api/v1/requests/", views_api.create, name="api_create"),
    path("api/v1/requests/<uuid:pk>/", views_api.detail, name="api_detail"),
    path("api/v1/requests/<uuid:pk>/files/<int:sub_id>/", views_api.file, name="api_file"),
]

from django.contrib import admin

from . import models


@admin.register(models.Request)
class RequestAdmin(admin.ModelAdmin):
    list_display = ("title", "org", "recipient_name", "status", "created_at")
    list_filter = ("status", "org")
    exclude = ("token",)


@admin.register(models.AuditEvent)
class AuditAdmin(admin.ModelAdmin):
    list_display = ("created_at", "org", "action", "actor", "request_title")
    list_filter = ("org", "action")

    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


admin.site.register([models.Organization, models.Membership, models.Pack, models.PackItem, models.RequestItem])

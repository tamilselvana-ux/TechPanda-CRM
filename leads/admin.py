from django.contrib import admin
from .models import Lead, LeadImportHistory, LeadAssignmentHistory, LeadStatusHistory, PipelineStatus

@admin.register(PipelineStatus)
class PipelineStatusAdmin(admin.ModelAdmin):
    list_display = ('name', 'stage_category', 'sort_order', 'is_active', 'is_system_default', 'created_at')
    list_filter = ('stage_category', 'is_active', 'is_system_default')
    search_fields = ('name', 'stage_category')
    ordering = ('sort_order', 'name')

@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ('name', 'phone', 'email', 'channel', 'status', 'current_owner_type', 'assigned_sales_head', 'assigned_telecaller', 'assigned_counselor', 'created_at')
    list_filter = ('status', 'current_owner_type', 'channel', 'assigned_sales_head', 'assigned_telecaller', 'assigned_counselor', 'created_at')
    search_fields = ('name', 'phone', 'email', 'notes')
    ordering = ('-created_at',)

    def get_queryset(self, request):
        # Django admin sees soft-deleted leads too (restore / audit).
        return Lead.all_objects.select_related('channel')

@admin.register(LeadImportHistory)
class LeadImportHistoryAdmin(admin.ModelAdmin):
    list_display = ('file_name', 'uploaded_by', 'uploaded_on', 'records', 'successful', 'failed', 'status')
    list_filter = ('status', 'uploaded_on')
    search_fields = ('file_name',)
    ordering = ('-uploaded_on',)

@admin.register(LeadAssignmentHistory)
class LeadAssignmentHistoryAdmin(admin.ModelAdmin):
    list_display = ('lead', 'from_role', 'to_role', 'from_user', 'to_user', 'branch', 'assigned_by', 'created_at')
    list_filter = ('from_role', 'to_role', 'branch', 'created_at')
    search_fields = ('lead__name', 'lead__phone', 'reason')
    ordering = ('-created_at',)

@admin.register(LeadStatusHistory)
class LeadStatusHistoryAdmin(admin.ModelAdmin):
    list_display = ('lead', 'old_status', 'new_status', 'changed_by', 'created_at')
    list_filter = ('old_status', 'new_status', 'created_at')
    search_fields = ('lead__name', 'lead__phone', 'remarks')
    ordering = ('-created_at',)


from .models_offers import ApprovedOffer

@admin.register(ApprovedOffer)
class ApprovedOfferAdmin(admin.ModelAdmin):
    list_display = ('title', 'category', 'product', 'branch', 'is_active', 'display_order', 'updated_at')
    list_filter = ('category', 'is_active', 'product', 'branch')
    search_fields = ('title', 'approved_text')
    list_editable = ('is_active', 'display_order')
    ordering = ('display_order', '-created_at')

# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from django.conf import settings
from django.contrib import admin, messages
from django.utils.decorators import method_decorator
from django.contrib.auth.decorators import login_required
from uw_saml.decorators import group_required
from django.db.models import F, Q
from django.http import HttpResponseRedirect
from django.urls import reverse
from training_provisioner.models import Import
from training_provisioner.models.training_course import TrainingCourse
from training_provisioner.models.enrollment import (
    Enrollment, EnrollmentHistoryEvent)
from training_provisioner.dao.group import is_admin_user


class SAMLAdminSite(admin.AdminSite):
    site_header = 'Student Training Provisioner Admin'

    def __init__(self, *args, **kwargs):
        super(SAMLAdminSite, self).__init__(*args, **kwargs)
        self._registry.update(admin.site._registry)

    def has_permission(self, request):
        return is_admin_user(request)

    def login(self, request, extra_context=None):
        if self.has_permission(request):
            index_path = reverse('admin:index', current_app=self.name)
            return HttpResponseRedirect(index_path)
        else:
            return HttpResponseRedirect('/not-authorized/')


class AbstractSAMLAdminModel():
    def has_add_permission(self, request):
        return is_admin_user(request)

    def has_change_permission(self, request, obj=None):
        return is_admin_user(request)

    def has_delete_permission(self, request, obj=None):
        return is_admin_user(request)

    def has_module_permission(self, request):
        return is_admin_user(request)


class AbstractSAMLReadOnlyAdminModel():
    def has_view_permission(self, request, obj=None):
        return is_admin_user(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return is_admin_user(request)

    def has_module_permission(self, request):
        return is_admin_user(request)


class SAMLAdminModel(AbstractSAMLAdminModel, admin.ModelAdmin):
    pass


class SAMLReadOnlyAdminModel(AbstractSAMLReadOnlyAdminModel, admin.ModelAdmin):
    pass


class SAMLAdminTrainingCourseModel(SAMLAdminModel):
    readonly_fields = ['creation_date', 'deleted_date']

    def get_readonly_fields(self, request, obj=None):
        dependent_fields = []

        if obj and obj.pk:  # editing an existing object
            dependent_fields = [
                'course_count', 'membership_type', 'course_type',
                'term_id', 'blueprint_course_id']

        return self.readonly_fields + dependent_fields


class ImportStatusFilter(admin.SimpleListFilter):
    title = 'import status'
    parameter_name = 'import_status'

    def lookups(self, request, model_admin):
        return (
            ('stuck', 'stuck (retrying + slow retry)'),
            (Enrollment.IMPORT_STATUS_RETRYING, 'retrying'),
            (Enrollment.IMPORT_STATUS_SLOW_RETRY, 'slow retry'),
            (Enrollment.IMPORT_STATUS_ABANDONED, 'abandoned (audit)'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset

        window_end = F('import_error_first_date') + \
            Enrollment.import_retry_window()
        tracked = queryset.filter(import_error_first_date__isnull=False,
                                  import_error_last_date__isnull=False)
        within = Q(import_error_last_date__lt=window_end)
        active = Q(deleted_date__isnull=True)

        if value == Enrollment.IMPORT_STATUS_RETRYING:
            return tracked.filter(within)
        elif value == Enrollment.IMPORT_STATUS_SLOW_RETRY:
            return tracked.filter(~within & active)
        elif value == Enrollment.IMPORT_STATUS_ABANDONED:
            return tracked.filter(~within & ~active)
        elif value == 'stuck':
            return tracked.filter(within | active)
        return queryset


class SAMLAdminEnrollmentModel(SAMLReadOnlyAdminModel):
    """Read-only admin interface for Enrollment model."""
    list_display = ['integration_id', 'course', 'section',
                    'eligible_terms_display', 'created_date', 'deleted_date',
                    'import_status_display']
    list_filter = [ImportStatusFilter, 'created_date', 'deleted_date',
                   'course__training_course']
    search_fields = ['integration_id', 'course__course_id']
    readonly_fields = ['integration_id', 'course', 'section',
                       'eligible_terms', 'created_date', 'deleted_date',
                       'priority', 'import_status_display',
                       'import_error_first_date', 'import_error_last_date',
                       'import_error_canvas_id', 'import_last_retry_date',
                       'import_retry_count']
    actions = ['restart_import_retry_window']

    def import_status_display(self, obj):
        return obj.import_status
    import_status_display.short_description = 'Import Status'

    @admin.action(description='Restart import retry window')
    def restart_import_retry_window(self, request, queryset):
        if not is_admin_user(request):
            self.message_user(request, 'Not authorized.', messages.ERROR)
            return

        count = 0
        for enrollment in queryset.select_related('course'):
            enrollment.clear_import_error_tracking()
            enrollment.requeue_for_import()
            count += 1

        self.message_user(
            request, f'Restarted import retry for {count} enrollment(s).')

    def eligible_terms_display(self, obj):
        """Display eligible terms as comma-separated string."""
        if obj.eligible_terms:
            return ', '.join(obj.eligible_terms)
        return 'None'
    eligible_terms_display.short_description = 'Eligible Terms'

    def has_view_permission(self, request, obj=None):
        return is_admin_user(request)


class SAMLAdminEnrollmentHistoryEventModel(SAMLReadOnlyAdminModel):
    """Read-only admin interface for EnrollmentHistoryEvent model."""
    list_display = ['timestamp', 'enrollment', 'event_type',
                    'integration_id', 'course_id', 'eligible_terms_display']
    list_filter = ['event_type', 'timestamp']
    search_fields = ['integration_id', 'course_id']
    readonly_fields = ['enrollment', 'event_type', 'integration_id',
                       'course_id', 'section_id', 'eligible_terms',
                       'previous_eligible_terms', 'timestamp']
    ordering = ['-timestamp']

    def eligible_terms_display(self, obj):
        """Display eligible terms as comma-separated string."""
        if obj.eligible_terms:
            return ', '.join(obj.eligible_terms)
        return 'None'
    eligible_terms_display.short_description = 'Eligible Terms'

    def has_view_permission(self, request, obj=None):
        return is_admin_user(request)


admin_site = SAMLAdminSite(name='SAMLAdmin')
admin_site.register(TrainingCourse, SAMLAdminTrainingCourseModel)
admin_site.register(Import, SAMLReadOnlyAdminModel)
admin_site.register(Enrollment, SAMLAdminEnrollmentModel)
admin_site.register(EnrollmentHistoryEvent,
                    SAMLAdminEnrollmentHistoryEventModel)

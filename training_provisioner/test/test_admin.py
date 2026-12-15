# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from django.conf import settings
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.auth.models import User
from training_provisioner.admin import admin_site
import mock


@override_settings(
    RESTCLIENTS_CANVAS_ACCOUNT_ID=123,
    STUDENTTRAINING_ADMIN_GROUP='u_acadev_unittest')
class AdminSiteLoginTest(TestCase):
    def setUp(self):
        self.url = reverse('admin:login')
        self.request = RequestFactory().get(
            self.url, HTTP_HOST='example.uw.edu')
        get_response = mock.MagicMock()
        middleware = SessionMiddleware(get_response)
        response = middleware(self.request)
        self.request.user = User.objects.create_user(username='jstaff')
        self.saml_user_data = {'uwnetid': ['jstaff']}
        self.request.session['samlUserdata'] = self.saml_user_data

    def test_admin_login(self):
        self.saml_user_data['isMemberOf'] = ['u_acadev_unittest']
        response = admin_site.login(self.request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('admin:index'))

    def test_unauthorized_admin_login(self):
        self.saml_user_data['isMemberOf'] = ['uw_member']
        response = admin_site.login(self.request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/not-authorized/')


@override_settings(
    RESTCLIENTS_CANVAS_ACCOUNT_ID=123,
    STUDENTTRAINING_ADMIN_GROUP='u_acadev_unittest')
class AdminSiteIndexTest(TestCase):
    def setUp(self):
        self.url = reverse('admin:index')
        self.request = RequestFactory().get(
            self.url, HTTP_HOST='example.uw.edu')
        get_response = mock.MagicMock()
        middleware = SessionMiddleware(get_response)
        response = middleware(self.request)
        self.request.user = User.objects.create_user(username='jstaff')
        self.saml_user_data = {'uwnetid': ['jstaff']}
        self.request.session['samlUserdata'] = self.saml_user_data

    def test_admin_view(self):
        self.saml_user_data['isMemberOf'] = ['u_acadev_unittest']
        response = admin_site.index(self.request)

        self.assertEqual(response.status_code, 200)

    def test_unauthorized_admin_view(self):
        self.saml_user_data['isMemberOf'] = ['uw_member']
        response = admin_site.index(self.request)

        self.assertContains(
            response,
            (b'You don\xe2\x80\x99t have permission '
             b'to view or edit anything').decode('utf-8'),
            status_code=200)


@override_settings(
    RESTCLIENTS_CANVAS_ACCOUNT_ID=123,
    STUDENTTRAINING_ADMIN_GROUP='u_acadev_unittest')
class AdminEnrollmentImportRetryTest(TestCase):
    fixtures = ['test_data/training_course.json']

    def setUp(self):
        from django.utils.timezone import now
        from datetime import timedelta
        from training_provisioner.models.course import Course
        from training_provisioner.models.enrollment import Enrollment
        from training_provisioner.models.training_course import (
            TrainingCourse)
        from training_provisioner.admin import (
            SAMLAdminEnrollmentModel, ImportStatusFilter)
        self.Enrollment = Enrollment
        self.ImportStatusFilter = ImportStatusFilter
        self.course = Course.objects.create(
            training_course=TrainingCourse.objects.get(pk=1),
            course_id='C001', course_ordinal=1, priority=Course.PRIORITY_NONE)

        def make(sid, deleted, first, last):
            return Enrollment.objects.create(
                integration_id=sid, course=self.course,
                priority=Enrollment.PRIORITY_NONE,
                deleted_date=now() if deleted else None,
                import_error_first_date=now() - timedelta(days=first),
                import_error_last_date=now() - timedelta(days=last),
                import_retry_count=2)

        self.retrying = make('1', False, 2, 1)
        self.slow = make('2', False, 20, 1)
        self.abandoned = make('3', True, 20, 1)
        self.ok = Enrollment.objects.create(
            integration_id='4', course=self.course,
            priority=Enrollment.PRIORITY_NONE)

        self.model_admin = SAMLAdminEnrollmentModel(Enrollment, admin_site)
        self.request = RequestFactory().get('/', HTTP_HOST='example.uw.edu')
        self.request.user = User.objects.create_user(username='jstaff')
        self.saml_user_data = {'uwnetid': ['jstaff'],
                               'isMemberOf': ['u_acadev_unittest']}
        SessionMiddleware(mock.MagicMock())(self.request)
        self.request.session['samlUserdata'] = self.saml_user_data

    def filtered(self, value):
        flt = self.ImportStatusFilter(
            self.request, {'import_status': [value]} if value else {},
            self.Enrollment, self.model_admin)
        return set(flt.queryset(
            self.request, self.Enrollment.objects.all()).values_list(
                'integration_id', flat=True))

    def test_status_column(self):
        display = self.model_admin.import_status_display
        self.assertEqual(display(self.ok), 'ok')
        self.assertEqual(display(self.retrying), 'retrying')
        self.assertEqual(display(self.slow), 'slow retry')
        self.assertEqual(display(self.abandoned), 'abandoned')

    def test_status_filter(self):
        self.assertEqual(self.filtered('stuck'), {'1', '2'})
        self.assertEqual(self.filtered('retrying'), {'1'})
        self.assertEqual(self.filtered('slow retry'), {'2'})
        self.assertEqual(self.filtered('abandoned'), {'3'})
        self.assertEqual(self.filtered(None), {'1', '2', '3', '4'})

    def test_restart_action(self):
        self.model_admin.message_user = mock.MagicMock()
        self.model_admin.restart_import_retry_window(
            self.request, self.Enrollment.objects.filter(
                pk=self.abandoned.pk))
        self.abandoned.refresh_from_db()
        self.course.refresh_from_db()
        self.assertIsNone(self.abandoned.import_error_first_date)
        self.assertEqual(self.abandoned.import_status, 'ok')
        self.assertEqual(self.abandoned.priority,
                         self.Enrollment.PRIORITY_DEFAULT)
        self.assertEqual(self.course.priority, self.course.PRIORITY_DEFAULT)

    def test_restart_action_denied_for_non_admin(self):
        self.saml_user_data['isMemberOf'] = ['uw_member']
        self.model_admin.message_user = mock.MagicMock()
        self.model_admin.restart_import_retry_window(
            self.request, self.Enrollment.objects.filter(
                pk=self.abandoned.pk))
        self.abandoned.refresh_from_db()
        self.assertIsNotNone(self.abandoned.import_error_first_date)

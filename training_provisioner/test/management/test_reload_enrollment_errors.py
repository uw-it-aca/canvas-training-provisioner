# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from django.test import override_settings
from django.utils.timezone import now
from restclients_core.exceptions import DataFailureException
from training_provisioner.test import TrainingCourseTestCase
from training_provisioner.models import Import
from training_provisioner.models.course import Course
from training_provisioner.models.section import Section
from training_provisioner.models.enrollment import Enrollment
from training_provisioner.models.training_course import TrainingCourse
from training_provisioner.dao.canvas_errors import get_csv_row
from datetime import timedelta
from types import SimpleNamespace
from mock import patch

CMD = 'training_provisioner.management.commands.reload_enrollment_errors.'


def row_info(course_id=None, section_id=None, integration_id='0123456',
             status='active'):
    def q(v):
        return 'nil' if v is None else f'"{v}"'
    return (f'[{{course_id: {q(course_id)}, section_id: {q(section_id)}, '
            f'user_integration_id: {q(integration_id)}, role: "student", '
            f'status: "{status}"}}]')


def sis_error(info, file='enrollments.csv',
              message='User not found for enrollment'):
    return SimpleNamespace(
        import_file=file, message=message, row_info=info, import_id=1)


class CSVRowParserTest(TrainingCourseTestCase):
    def test_parse(self):
        row = get_csv_row(row_info('C1', None, '0123456', 'inactive'))
        self.assertEqual(row['course_id'], 'C1')
        self.assertIsNone(row['section_id'])
        self.assertEqual(row['status'], 'inactive')

    def test_quoted_comma(self):
        row = get_csv_row('[{course_id: "A, B", section_id: nil}]')
        self.assertEqual(row['course_id'], 'A, B')

    def test_malformed(self):
        for bad in ('', 'garbage', '[{course_id: ', '[]', '[1]', None):
            self.assertIsNone(get_csv_row(bad))


class ReloadEnrollmentErrorsTest(TrainingCourseTestCase):
    def setUp(self):
        tc = TrainingCourse.objects.get(pk=1)
        self.course = Course.objects.create(
            training_course=tc, course_id='C001', course_ordinal=1,
            priority=Course.PRIORITY_NONE)
        self.course2 = Course.objects.create(
            training_course=tc, course_id='C002', course_ordinal=2,
            priority=Course.PRIORITY_NONE)
        self.section = Section.objects.create(
            course=self.course2, section_id='C002-A', section_ordinal=1)
        self.errors = {}
        self.missing = {}

        self.status_patch = patch(CMD + 'get_sis_import_status',
                                  side_effect=self._status)
        self.errors_patch = patch(CMD + 'get_import_errors',
                                  side_effect=self._errors)
        self.status_patch.start()
        self.errors_patch.start()
        self.addCleanup(self.status_patch.stop)
        self.addCleanup(self.errors_patch.stop)

    def _status(self, canvas_id):
        if canvas_id in self.missing:
            raise DataFailureException('url', self.missing[canvas_id], '')
        return SimpleNamespace(import_id=int(canvas_id))

    def _errors(self, sis_import):
        return self.errors.get(str(sis_import.import_id), [])

    def make_import(self, canvas_id, age_days=0, **kwargs):
        defaults = dict(
            csv_type='course', canvas_id=str(canvas_id), post_status=200,
            canvas_state='imported_with_messages', canvas_progress=100)
        defaults.update(kwargs)
        imp = Import.objects.create(**defaults)
        Import.objects.filter(pk=imp.pk).update(
            added_date=now() - timedelta(days=age_days))
        imp.refresh_from_db()
        return imp

    def make_enrollment(self, integration_id='0123456', course=None,
                        section=None, deleted=False, **kwargs):
        return Enrollment.objects.create(
            integration_id=integration_id, course=course or self.course,
            section=section, priority=Enrollment.PRIORITY_NONE,
            deleted_date=now() if deleted else None, **kwargs)

    def run_cmd(self, *args):
        self._call_command('reload_enrollment_errors', *args)

    def fail(self, canvas_id, *infos):
        self.errors[str(canvas_id)] = [sis_error(i) for i in infos]

    def test_active_failure_requeued(self):
        e = self.make_enrollment()
        e.provisioned_date = now()
        e.queue_id = '99'
        e.save()
        imp = self.make_import(1)
        self.fail(1, row_info('C001'))

        self.run_cmd()

        e.refresh_from_db()
        self.course.refresh_from_db()
        imp.refresh_from_db()
        self.assertEqual(e.priority, Enrollment.PRIORITY_DEFAULT)
        self.assertIsNone(e.provisioned_date)
        self.assertIsNone(e.queue_id)
        self.assertEqual(e.import_retry_count, 1)
        self.assertEqual(e.import_error_first_date, imp.added_date)
        self.assertEqual(e.import_error_canvas_id, '1')
        self.assertEqual(self.course.priority, Course.PRIORITY_DEFAULT)
        self.assertIsNotNone(imp.errors_reconciled_date)
        self.assertEqual(e.import_status, 'retrying')

        self.course.queue_id = '7'
        self.course.save()
        self.assertEqual(
            [e.pk], [x.pk for x in Enrollment.objects.course_imports(
                self.course)])

    def test_inactive_failure_matches_deleted_row_only(self):
        old = self.make_enrollment(deleted=True, course=self.course,
                                   section=None)
        # same student, active in the other course: must not be confused
        other = self.make_enrollment(course=self.course2,
                                     section=self.section)
        self.make_import(1)
        self.fail(1, row_info('C001', None, '0123456', 'inactive'))

        self.run_cmd()

        old.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(old.import_retry_count, 1)
        self.assertEqual(other.import_retry_count, 0)

    def test_active_and_inactive_in_same_course(self):
        # soft-deleted and active rows for one student in one course
        sec = Section.objects.create(
            course=self.course, section_id='C001-A', section_ordinal=1)
        deleted = self.make_enrollment(deleted=True)
        active = self.make_enrollment(section=sec)
        self.make_import(1)
        self.fail(1, row_info('C001', None, '0123456', 'inactive'))
        self.run_cmd()
        deleted.refresh_from_db()
        active.refresh_from_db()
        self.assertEqual(deleted.import_retry_count, 1)
        self.assertEqual(active.import_retry_count, 0)

    def test_section_and_unsectioned_matching(self):
        unsectioned = self.make_enrollment('0111111')
        sectioned = self.make_enrollment(
            '0222222', course=self.course2, section=self.section)
        self.make_import(1)
        self.fail(1,
                  row_info('C001', None, '0111111'),
                  row_info(None, 'C002-A', '0222222'),
                  row_info(None, None, '0333333'))
        with self.assertLogs(CMD.rstrip('.'), 'ERROR'):
            self.run_cmd()
        unsectioned.refresh_from_db()
        sectioned.refresh_from_db()
        self.assertEqual(unsectioned.import_retry_count, 1)
        self.assertEqual(sectioned.import_retry_count, 1)

    def test_unpadded_integration_id(self):
        e = self.make_enrollment('123456')
        self.make_import(1)
        self.fail(1, row_info('C001', None, '0123456'))
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_only_user_not_found_enrollments(self):
        e = self.make_enrollment()
        self.make_import(1)
        self.errors['1'] = [
            sis_error(row_info('C001'), file='courses.csv'),
            sis_error(row_info('C001'), message='Something else')]
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 0)

    def test_inactive_abandoned_after_window(self):
        first = now() - timedelta(days=10)
        e = self.make_enrollment(
            deleted=True, import_error_first_date=first,
            import_error_last_date=now() - timedelta(days=4),
            import_error_canvas_id='0', import_retry_count=3,
            import_last_retry_date=now() - timedelta(days=2))
        self.make_import(1, age_days=1)
        self.fail(1, row_info('C001', None, '0123456', 'inactive'))

        with self.assertLogs(CMD.rstrip('.'), 'WARNING') as logs:
            self.run_cmd()

        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 3)
        self.assertEqual(e.priority, Enrollment.PRIORITY_NONE)
        self.assertEqual(e.import_status, 'abandoned')
        self.assertEqual(
            1, len([m for m in logs.output if 'Abandoning' in m]))

        # not logged again once already past the window
        self.make_import(2)
        self.fail(2, row_info('C001', None, '0123456', 'inactive'))
        with self.assertNoLogs(CMD.rstrip('.'), 'WARNING'):
            self.run_cmd()

    def test_active_slow_retry(self):
        e = self.make_enrollment(
            import_error_first_date=now() - timedelta(days=10),
            import_error_last_date=now() - timedelta(days=3),
            import_error_canvas_id='0', import_retry_count=5,
            import_last_retry_date=now() - timedelta(days=2))
        self.make_import(1, age_days=1)
        self.fail(1, row_info('C001'))

        self.run_cmd()  # retried 2 days ago: not due
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 5)
        self.assertEqual(e.import_status, 'slow retry')

        Enrollment.objects.filter(pk=e.pk).update(
            import_last_retry_date=now() - timedelta(days=8),
            import_error_last_date=now() - timedelta(days=9))
        self.make_import(2)
        self.fail(2, row_info('C001'))
        self.run_cmd()  # due
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 6)
        self.assertEqual(e.priority, Enrollment.PRIORITY_DEFAULT)

    def test_soft_deleted_active_row_not_retried(self):
        # sync soft-deleted the enrollment: the active failure matches
        # nothing and the deactivation row has its own clean state
        e = self.make_enrollment(deleted=True)
        self.make_import(1)
        self.fail(1, row_info('C001', None, '0123456', 'active'))
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 0)

    @override_settings(TRAINING_IMPORT_ENROLLMENT_RETRY_DAYS=2)
    def test_window_setting(self):
        e = self.make_enrollment(
            deleted=True, import_error_first_date=now() - timedelta(days=4),
            import_error_last_date=now() - timedelta(days=3),
            import_error_canvas_id='0', import_retry_count=1,
            import_last_retry_date=now() - timedelta(days=2))
        self.make_import(1)
        self.fail(1, row_info('C001', None, '0123456', 'inactive'))
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_streak_cleared(self):
        retried = now() - timedelta(hours=30)
        e = self.make_enrollment(
            import_error_first_date=now() - timedelta(days=3),
            import_error_last_date=now() - timedelta(days=2),
            import_error_canvas_id='0', import_retry_count=2,
            import_last_retry_date=retried)
        # abandoned row was never re-sent; must keep its tracking
        ab = self.make_enrollment(
            '0999999', deleted=True,
            import_error_first_date=now() - timedelta(days=12),
            import_error_last_date=now() - timedelta(days=4),
            import_error_canvas_id='0', import_retry_count=3,
            import_last_retry_date=now() - timedelta(days=5))
        self.make_import(1, age_days=1)
        self.errors['1'] = []
        self.run_cmd()
        e.refresh_from_db()
        ab.refresh_from_db()
        self.assertIsNone(e.import_error_first_date)
        self.assertEqual(e.import_retry_count, 0)
        self.assertEqual(e.import_status, 'ok')
        self.assertIsNotNone(ab.import_error_first_date)

    def test_clean_import_clears_tracking(self):
        e = self.make_enrollment(
            import_error_first_date=now() - timedelta(days=1),
            import_error_last_date=now() - timedelta(days=1),
            import_retry_count=1)
        imp = self.make_import(
            1, canvas_state='importing', canvas_progress=0)
        Enrollment.objects.filter(pk=e.pk).update(queue_id=str(imp.pk))
        sis = SimpleNamespace(
            workflow_state='imported', progress=100,
            processing_warnings=[], processing_errors=[])
        with patch('training_provisioner.models.get_sis_import_status',
                   return_value=sis):
            imp.update_import_status()
        e.refresh_from_db()
        self.assertIsNone(e.import_error_first_date)
        self.assertEqual(e.import_retry_count, 0)

    def test_foreign_imports_ignored(self):
        e = self.make_enrollment()
        self.make_import(5)
        self.fail(5, row_info('C001'))
        self.fail(99, row_info('C001', None, '0999999'))  # not ours
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_catch_up_oldest_first(self):
        self.make_import(2, age_days=1)
        self.make_import(1, age_days=2)
        calls = []
        self.status_patch.stop()
        with patch(CMD + 'get_sis_import_status',
                   side_effect=lambda cid: calls.append(cid) or
                   SimpleNamespace(import_id=int(cid))):
            self.run_cmd()
        self.status_patch.start()
        self.assertEqual(calls, ['1', '2'])

    def test_404_marks_reconciled_and_continues(self):
        e = self.make_enrollment()
        gone = self.make_import(1, age_days=2)
        flaky = self.make_import(2, age_days=1)
        ok = self.make_import(3)
        self.missing = {'1': 404, '2': 500}
        self.fail(3, row_info('C001'))

        self.run_cmd()

        for imp in (gone, flaky, ok):
            imp.refresh_from_db()
        self.assertIsNotNone(gone.errors_reconciled_date)
        self.assertIsNone(flaky.errors_reconciled_date)
        self.assertIsNotNone(ok.errors_reconciled_date)
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_idempotent(self):
        e = self.make_enrollment()
        self.make_import(1)
        self.fail(1, row_info('C001'))
        self.run_cmd()
        self.run_cmd()
        self.run_cmd('1')  # manual rerun of the same import
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_manual_import_id_ignores_reconciled(self):
        e = self.make_enrollment()
        imp = self.make_import(1, errors_reconciled_date=now())
        self.fail(1, row_info('C001'))
        self.run_cmd()
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 0)
        self.run_cmd('1')
        e.refresh_from_db()
        self.assertEqual(e.import_retry_count, 1)

    def test_sync_clears_tracking(self):
        e = self.make_enrollment(
            import_error_first_date=now(), import_error_last_date=now(),
            import_retry_count=2)
        e.clear_import_error_tracking()
        self.assertEqual(e.import_status, 'ok')

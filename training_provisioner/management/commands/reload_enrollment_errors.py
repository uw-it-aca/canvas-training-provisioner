# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from django.core.management.base import BaseCommand
from django.db.models import F
from django.utils.timezone import now
from restclients_core.exceptions import DataFailureException
from training_provisioner.models import Import
from training_provisioner.models.enrollment import Enrollment
from training_provisioner.dao.canvas import (
    get_sis_import_status, get_import_errors)
from training_provisioner.dao.canvas_errors import get_csv_row
from collections import Counter
from logging import getLogger


logger = getLogger(__name__)

USER_NOT_FOUND = 'User not found for enrollment'


class Command(BaseCommand):
    help = "Re-queue enrollments Canvas rejected in our course imports"

    def add_arguments(self, parser):
        parser.add_argument(
            'import_id', type=int, nargs='?', default=None,
            help=('Canvas SIS Import ID to process, regardless of whether '
                  'it was already reconciled.  Default is all unreconciled '
                  'course imports with errors, oldest first.'))

    def handle(self, *args, **options):
        import_id = options.get('import_id')
        if import_id:
            imp = Import.objects.filter(
                csv_type='course', canvas_id=str(import_id)).first()
            self.reconcile_import(str(import_id), imp)
        else:
            for imp in Import.objects.find_unreconciled_course_errors():
                self.reconcile_import(imp.canvas_id, imp)

    def reconcile_import(self, canvas_id, imp=None):
        added_date = imp.added_date if imp else now()

        try:
            sis_import = get_sis_import_status(canvas_id)
            sis_errors = get_import_errors(sis_import)
        except DataFailureException as ex:
            if ex.status == 404:
                logger.info(f"Canvas import {canvas_id} no longer available, "
                            "marking reconciled")
                self.mark_reconciled(imp)
            else:
                logger.error(f"Canvas import {canvas_id} unavailable, will "
                             f"retry on next run: {ex}")
            return

        stats = Counter()
        seen = set()
        for sis_error in sis_errors:
            if (sis_error.import_file == 'enrollments.csv' and
                    sis_error.message.startswith(USER_NOT_FOUND)):
                stats['failed'] += 1
                self.process_error(
                    sis_error, canvas_id, added_date, stats, seen)

        stats['cleared'] = self.clear_resolved(canvas_id, added_date, seen)
        self.mark_reconciled(imp)

        logger.info(
            f"Canvas import {canvas_id}: {stats['failed']} failed rows, "
            f"{stats['requeued']} re-queued, {stats['exhausted']} exhausted, "
            f"{stats['waiting']} waiting, {stats['unmatched']} unmatched, "
            f"{stats['unparsed']} parse failures, "
            f"{stats['cleared']} cleared")

    def mark_reconciled(self, imp):
        if imp:
            imp.errors_reconciled_date = now()
            imp.save()

    def process_error(self, sis_error, canvas_id, added_date, stats, seen):
        row = get_csv_row(sis_error.row_info)
        if not row:
            logger.error(f"Malformed row: {sis_error.row_info}")
            stats['unparsed'] += 1
            return

        enrollment = self.find_enrollment(row)
        if enrollment is False:
            logger.error(f"Unusable row: {sis_error.row_info}")
            stats['unparsed'] += 1
            return
        elif enrollment is None:
            logger.debug(f"No enrollment matches: {sis_error.row_info}")
            stats['unmatched'] += 1
            return

        seen.add(enrollment.pk)

        if (enrollment.import_last_retry_date and
                enrollment.import_last_retry_date > added_date):
            # already re-queued since this import was created
            stats['waiting'] += 1
            return

        window = Enrollment.import_retry_window()
        previous_last_date = enrollment.import_error_last_date
        was_past_window = (
            enrollment.import_error_first_date is not None and
            previous_last_date is not None and
            previous_last_date - enrollment.import_error_first_date >= window)

        if enrollment.import_error_first_date is None:
            enrollment.import_error_first_date = added_date
        enrollment.import_error_last_date = added_date
        enrollment.import_error_canvas_id = canvas_id

        past_window = (
            added_date - enrollment.import_error_first_date >= window)

        if not past_window or (
                enrollment.is_active and self.slow_retry_due(enrollment)):
            enrollment.requeue_for_import()
            stats['requeued'] += 1
            logger.info(f"Re-queue enrollment {enrollment.integration_id} in "
                        f"{self.target_id(enrollment)} "
                        f"(status {enrollment.import_status})")
            return

        enrollment.save()
        if enrollment.is_active:
            stats['waiting'] += 1
        else:
            stats['exhausted'] += 1
            if not was_past_window:
                logger.warning(
                    f"Abandoning failed deactivation of "
                    f"{enrollment.integration_id} in "
                    f"{self.target_id(enrollment)} after {window.days} days")

    def slow_retry_due(self, enrollment):
        return (enrollment.import_last_retry_date is None or
                now() - enrollment.import_last_retry_date >=
                Enrollment.import_slow_retry_interval())

    def target_id(self, enrollment):
        return (enrollment.section.section_id if enrollment.section
                else enrollment.course.course_id)

    def find_enrollment(self, row):
        """
        Returns the matching Enrollment, None if there is no match or
        False if the row cannot be interpreted.
        """
        integration_id = row.get('user_integration_id')
        course_id = row.get('course_id')
        section_id = row.get('section_id')
        status = row.get('status')

        if not integration_id or status not in ('active', 'inactive'):
            return False

        if section_id:
            # EnrollmentCSV blanks course_id when a section is present
            target = {'section__section_id': section_id}
        elif course_id:
            target = {'course__course_id': course_id,
                      'section__isnull': True}
        else:
            return False

        integration_id = str(integration_id)
        unpadded = integration_id.lstrip('0')
        ids = {integration_id, unpadded} - {''}

        return Enrollment.objects.filter(
            integration_id__in=ids,
            deleted_date__isnull=(status == 'active'),
            **target).select_related('course', 'section').first()

    def clear_resolved(self, canvas_id, added_date, seen):
        # Tracked enrollments re-queued before this import was created but
        # absent from its errors were sent and accepted.
        return Enrollment.objects.filter(
            import_error_first_date__isnull=False,
            import_retry_count__gt=0,
            import_last_retry_date__lte=added_date,
            import_last_retry_date__gt=F('import_error_last_date')
        ).exclude(
            pk__in=seen
        ).exclude(
            import_error_canvas_id=canvas_id
        ).update(
            import_error_first_date=None,
            import_error_last_date=None,
            import_error_canvas_id=None,
            import_last_retry_date=None,
            import_retry_count=0)

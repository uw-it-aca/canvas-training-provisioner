# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from django.db import models
from django.db.models import Q
from django.utils.timezone import localtime
from training_provisioner.dao.canvas import (
    sis_import_by_path, get_sis_import_status, delete_sis_import)
from training_provisioner.exceptions import MissingImportPathException
from restclients_core.exceptions import DataFailureException
from prometheus_client import Counter
from importlib import import_module
from datetime import datetime, timezone
from logging import getLogger
import json
import re

logger = getLogger(__name__)
warning_counter = Counter('studenttraining_import_warnings_total',
                          ('Total number of warnings encountered '
                           'during SIS imports'))
error_counter = Counter('studenttraining_import_errors_total',
                        ('Total number of errors encountered '
                         'during SIS imports'))


class ImportResource(models.Model):
    PRIORITY_NONE = 0
    PRIORITY_DEFAULT = 1
    PRIORITY_HIGH = 2
    PRIORITY_IMMEDIATE = 3

    PRIORITY_CHOICES = (
        (PRIORITY_NONE, 'none'),
        (PRIORITY_DEFAULT, 'normal'),
        (PRIORITY_HIGH, 'high'),
        (PRIORITY_IMMEDIATE, 'immediate')
    )

    class Meta:
        abstract = True


class ImportManager(models.Manager):
    def find_by_requires_update(self):
        return super(ImportManager, self).get_queryset().filter(
            (Q(canvas_warnings__isnull=True) &
                Q(canvas_errors__isnull=True)) | Q(monitor_status__gte=500),
            canvas_id__isnull=False,
            post_status=200)

    def find_unreconciled_course_errors(self):
        # Course imports Canvas finished with messages, whose failed
        # enrollment rows have not yet been reviewed for retry.
        return super(ImportManager, self).get_queryset().filter(
            csv_type='course',
            canvas_id__isnull=False,
            post_status=200,
            canvas_state='imported_with_messages',
            canvas_progress=100,
            errors_reconciled_date__isnull=True).order_by('added_date', 'pk')

    def find_unposted(self):
        # Imports that attempted a SIS post (post_status was set by
        # import_csv) but never got a canvas_id back, eg. due to a
        # timeout or other failure. These are invisible to
        # find_by_requires_update() and left their dependent models
        # permanently queued unless cleaned up.
        return super(ImportManager, self).get_queryset().filter(
            canvas_id__isnull=True,
            post_status__isnull=False).exclude(post_status=200)


class Import(models.Model):
    """ Represents a set of files that have been queued for import.
    """
    CSV_TYPE_CHOICES = (
        ('course', 'training_provisioner.models.course.Course'),
        ('section', 'training_provisioner.models.section.Section'),
        ('enrollment', 'training_provisioner.models.enrollment.Enrollment'),
    )

    csv_type = models.SlugField(max_length=20, choices=CSV_TYPE_CHOICES)
    csv_path = models.CharField(max_length=80, null=True)
    csv_errors = models.TextField(null=True)
    added_date = models.DateTimeField(auto_now_add=True)
    priority = models.SmallIntegerField(
        default=ImportResource.PRIORITY_DEFAULT,
        choices=ImportResource.PRIORITY_CHOICES)
    override_sis_stickiness = models.BooleanField(default=False)
    post_status = models.SmallIntegerField(null=True)
    monitor_date = models.DateTimeField(null=True)
    monitor_status = models.SmallIntegerField(null=True)
    canvas_id = models.CharField(max_length=30, null=True)
    canvas_state = models.CharField(max_length=80, null=True)
    canvas_progress = models.SmallIntegerField(default=0)
    canvas_warnings = models.TextField(null=True)
    canvas_errors = models.TextField(null=True)
    errors_reconciled_date = models.DateTimeField(null=True)

    objects = ImportManager()

    @property
    def type_name(self):
        model_cls = self.get_csv_type_display()
        if model_cls:
            modname, _, clsname = model_cls.rpartition('.')
            return clsname

    def import_csv(self):
        """
        Imports all csv files for the passed import object, as a zipped
        archive.
        """
        if not self.csv_path:
            raise MissingImportPathException()

        sis_import = None  # Ensure this exists if except block below is used
        try:
            sis_import = sis_import_by_path(
                self.csv_path, self.override_sis_stickiness)
            self.post_status = 200
            self.canvas_id = sis_import.import_id
            self.canvas_state = sis_import.workflow_state
        except DataFailureException as ex:
            self.post_status = ex.status
            self.canvas_errors = str(ex)

        self.save()

        return sis_import

    def update_import_status(self):
        """
        Updates import attributes, based on the sis import resource.
        """
        try:
            sis_import = get_sis_import_status(self.canvas_id)
            self.monitor_status = 200
            self.monitor_date = datetime.now(timezone.utc)
            self.canvas_state = sis_import.workflow_state
            self.canvas_progress = sis_import.progress
            self.canvas_warnings = None
            self.canvas_errors = None

            warnings = self._process_warnings(sis_import.processing_warnings)
            if len(warnings):
                warning_counter.inc(len(warnings))
                self.canvas_warnings = json.dumps(warnings)

            if len(sis_import.processing_errors):
                error_counter.inc(len(sis_import.processing_errors))
                self.canvas_errors = json.dumps(sis_import.processing_errors)

        except (DataFailureException, KeyError) as ex:
            logger.info('Monitor error: {}'.format(ex))
            return

        if self.is_cleanly_imported():
            self.dependent_model(
                'training_provisioner.models.enrollment.Enrollment'
            ).objects.clear_import_error_tracking(self)
            self.delete()
        else:
            self.save()
            if self.is_imported():
                self.dequeue_dependent_models()

    def is_completed(self):
        return (self.post_status == 200 and
                self.canvas_progress == 100)

    def is_cleanly_imported(self):
        return (self.is_imported() and
                self.canvas_warnings is None and
                self.canvas_errors is None)

    def is_imported(self):
        return (self.is_completed() and
                self.canvas_state is not None and
                re.match(r'^imported', self.canvas_state) is not None)

    def dependent_model(self, model_cls):
        try:
            modname, _, clsname = model_cls.rpartition('.')
            module = import_module(modname)
            return getattr(module, clsname)
        except ValueError as ex:
            raise ImportError('Model "{}" not found: {}'.format(model_cls, ex))

    def queued_objects(self):
        return self.dependent_model(
            self.get_csv_type_display()).objects.queued(self.pk)

    def dequeue_dependent_models(self):
        for csv_type, model_cls in self.CSV_TYPE_CHOICES:
            self.dependent_model(model_cls).objects.dequeue(self)

    def delete(self, *args, **kwargs):
        self.dequeue_dependent_models()
        if self.canvas_id and not self.is_completed():
            try:
                delete_sis_import(self.canvas_id)
            except DataFailureException as ex:
                logger.info('PUT sis_import failed: {}'.format(ex))
        return super(Import, self).delete(*args, **kwargs)

    def _process_warnings(self, warnings):
        return [w for w in warnings if not re.search(
            '-(MSIS|THLEAD)-(480|550|601)-', w[-1])]

    def json_data(self):
        return {
            "queue_id": self.pk,
            "type": self.csv_type,
            "csv_path": self.csv_path,
            "type_name": self.type_name,
            "added_date": localtime(self.added_date).isoformat(),
            "priority": ImportResource.PRIORITY_CHOICES[self.priority][1],
            "override_sis_stickiness": self.override_sis_stickiness,
            "csv_errors": self.csv_errors,
            "post_status": self.post_status,
            "canvas_state": self.canvas_state,
            "canvas_progress": self.canvas_progress,
            "canvas_warnings": self.canvas_warnings,
            "canvas_errors": self.canvas_errors,
            "canvas_id": self.canvas_id,
        }

    def __str__(self):
        return f"{self.type_name} import {self.csv_path}"

    class Meta:
        db_table = 'import'

# Copyright 2026 UW-IT, University of Washington
# SPDX-License-Identifier: Apache-2.0

from logging import getLogger
import json
import re


logger = getLogger(__name__)


def get_csv_row(row_info):
    """
    Parse the Ruby-hash style `row_info` string of a Canvas SIS import error
    into a dict.
    
    An error row from the API looks like this:

    ```
    {
    "sis_import_id": 123,
    "file": "enrollments.csv",
    "message": "User not found for enrollment (User ID: , Course ID: AY2026-2027-101-BLUEPRINT_216-013, Section ID: )",
    "row_info": "[{course_id: \"AY2026-2027-101-BLUEPRINT_216-013\", section_id: nil, user_id: nil, user_integration_id: \"2601234\", role: \"student\", status: \"active\", associated_user_id: nil, temporary_enrollment_source_user_id: nil, root_account_id: \"uw.test.instructure.com\", role_id: nil, limit_section_privileges: nil, notify: nil, start_date: nil, end_date: nil}]",
    "row": 101
    }
    ```

    Returns None if it cannot be parsed; never raises.
    """
    try:
        # map hokey ruby string to json
        json_row = re.sub(r'([{ ])([A-Za-z_]+):', '\\1"\\2":', row_info)
        json_row = re.sub(r' nil([,}\]])', ' null\\1', json_row)
        row = json.loads(json_row)
        if isinstance(row, list):
            row = row[0]
        return row if isinstance(row, dict) else None
    except Exception as ex:
        logger.debug(f"Unparseable row_info ({ex}): {row_info}")
        return None

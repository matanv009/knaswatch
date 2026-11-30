"""Automatic permits must run at 09:00, independently of fines retries."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from knaswatch import schedule

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class PermitScheduleTests(unittest.TestCase):
    def test_install_separates_exact_morning_permits_from_fines_retries(self):
        with patch.object(schedule.sys, "platform", "win32"), \
                patch.object(schedule, "ensure_dir"), \
                patch.object(schedule, "_register_task") as register:
            schedule.create_task()

        self.assertEqual(register.call_count, 2)
        permit_call, fines_call = register.call_args_list
        self.assertEqual(permit_call.args[0], schedule.PERMIT_TASK_NAME)
        permit = ET.fromstring(permit_call.args[1])
        triggers = permit.findall("t:Triggers/t:CalendarTrigger", NS)
        self.assertEqual(len(triggers), 1)
        self.assertTrue(triggers[0].findtext("t:StartBoundary", namespaces=NS).endswith("T09:00:00"))
        self.assertEqual(triggers[0].findtext("t:RandomDelay", namespaces=NS), "PT0S")
        self.assertEqual(permit.findtext("t:Settings/t:StartWhenAvailable", namespaces=NS), "false")
        self.assertTrue(permit.findtext("t:Actions/t:Exec/t:Arguments", namespaces=NS).endswith('" permits'))
        self.assertEqual(permit.findtext("t:Principals/t:Principal/t:LogonType", namespaces=NS), "InteractiveToken")

        self.assertEqual(fines_call.args[0], schedule.TASK_NAME)
        fines = ET.fromstring(fines_call.args[1])
        self.assertEqual(len(fines.findall("t:Triggers/t:CalendarTrigger", NS)), 3)
        self.assertIn("--skip-permits", fines.findtext("t:Actions/t:Exec/t:Arguments", namespaces=NS))
        self.assertEqual(fines.findtext("t:Settings/t:StartWhenAvailable", namespaces=NS), "true")

    def test_unschedule_removes_both_tasks(self):
        with patch.object(schedule.subprocess, "run") as run:
            schedule.delete_task()
        self.assertEqual([call.args[0][3] for call in run.call_args_list],
                         [schedule.TASK_NAME, schedule.PERMIT_TASK_NAME])


if __name__ == "__main__":
    unittest.main()

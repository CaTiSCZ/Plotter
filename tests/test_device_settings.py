import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scada


class FakeManager:
    def __init__(self):
        self.devices = {}

    def set_trigger_signal(self, signal):
        pass

    def clear(self):
        self.devices.clear()

    def add_device(self, ip, port):
        self.devices[ip] = port

    def shutdown(self):
        pass


class DeviceSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = scada.QApplication.instance() or scada.QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, 'device_settings.json')
        self.path_patch = patch.object(scada, 'DEVICE_CONFIG_PATH', self.config_path)
        self.path_patch.start()
        self.manager = FakeManager()
        self.gui = scada.Plotter(self.manager)

    def tearDown(self):
        self.gui.close()
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_apply_and_restart_preserve_all_rows(self):
        self.gui._initialize_devices('192.168.10.10', 2, False)
        self.assertFalse(os.path.exists(self.config_path))
        self.gui.device_edits[0].setText('127.0.0.1:1234')
        self.gui.device_edits[1].setText('10.2.3.40:4567')
        self.gui.device_edits[2].setText('10.9.8.7:8888')
        self.gui.device_checks[1].setChecked(False)
        self.gui.device_checks[2].setChecked(True)
        self.gui.apply_btn.click()
        saved = [(edit.text(), check.isChecked())
                 for edit, check in zip(self.gui.device_edits, self.gui.device_checks)]
        self.assertEqual(self.manager.devices, {'127.0.0.1': 1234, '10.9.8.7': 8888})

        self.gui._initialize_devices('192.168.10.10', 5, False)
        restored = [(edit.text(), check.isChecked())
                    for edit, check in zip(self.gui.device_edits, self.gui.device_checks)]
        self.assertEqual(restored, saved)
        self.assertEqual(self.manager.devices, {'127.0.0.1': 1234, '10.9.8.7': 8888})
        self.assertTrue(self.gui.receiver_edit.text().startswith('127.0.0.1:'))

        with open(self.config_path, encoding='utf-8') as config_file:
            before_debug = config_file.read()
        self.gui._initialize_devices('192.168.10.10', 5, True)
        self.assertEqual([check.isChecked() for check in self.gui.device_checks],
                         [True] + [False] * (len(self.gui.device_checks) - 1))
        with open(self.config_path, encoding='utf-8') as config_file:
            self.assertEqual(config_file.read(), before_debug)

    def test_invalid_file_is_reported_and_not_overwritten_at_startup(self):
        invalid = json.dumps({'devices': [{'address': '10.0.0.5', 'enabled': 'false'}]})
        with open(self.config_path, 'w', encoding='utf-8') as config_file:
            config_file.write(invalid)
        with self.assertLogs(self.gui._logger, level='ERROR') as logs:
            self.gui._initialize_devices('192.168.10.10', 2, False)
        self.assertIn('Cannot load device settings', logs.output[0])
        self.assertEqual([check.isChecked() for check in self.gui.device_checks],
                         [True, True] + [False] * (len(self.gui.device_checks) - 2))
        with open(self.config_path, encoding='utf-8') as config_file:
            self.assertEqual(config_file.read(), invalid)

    def test_write_failure_is_reported_and_preserves_previous_file(self):
        with open(self.config_path, 'w', encoding='utf-8') as config_file:
            config_file.write('previous settings')
        with patch.object(scada.os, 'replace', side_effect=OSError('write failed')):
            with self.assertLogs(self.gui._logger, level='ERROR') as logs:
                self.gui._apply_devices()
        self.assertIn('Cannot save device settings', logs.output[0])
        with open(self.config_path, encoding='utf-8') as config_file:
            self.assertEqual(config_file.read(), 'previous settings')
        self.assertEqual(os.listdir(self.temp_dir.name), ['device_settings.json'])


if __name__ == '__main__':
    unittest.main()

import os
import sys
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scada


class FakeManager:
    def set_trigger_signal(self, signal):
        pass

    def shutdown(self):
        pass


class DevicePanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = scada.QApplication.instance() or scada.QApplication([])

    def setUp(self):
        self.gui = scada.Plotter(FakeManager())
        self.gui.show()
        self.app.processEvents()

    def tearDown(self):
        self.gui.close()

    def test_all_device_rows_fit_when_expanded_at_startup(self):
        self.assertEqual(len(self.gui.device_edits), 9)
        self.assertTrue(self.gui.device_toggle_btn.isChecked())
        self.assertTrue(self.gui.device_scroll.isVisible())
        self.assertEqual(self.gui.device_scroll.verticalScrollBar().maximum(), 0)

    def test_toggle_preserves_settings_and_gives_space_to_graph(self):
        self.gui.device_edits[0].setText('192.168.1.1:1234')
        expanded_height = self.gui.plot_widget.height()
        self.gui.device_toggle_btn.click()
        self.app.processEvents()
        self.assertFalse(self.gui.device_scroll.isVisible())
        self.assertGreater(self.gui.plot_widget.height(), expanded_height)

        self.gui.device_toggle_btn.click()
        self.app.processEvents()
        self.assertTrue(self.gui.device_scroll.isVisible())
        self.assertEqual(self.gui.device_edits[0].text(), '192.168.1.1:1234')
        self.assertEqual(self.gui.device_scroll.verticalScrollBar().maximum(), 0)


if __name__ == '__main__':
    unittest.main()

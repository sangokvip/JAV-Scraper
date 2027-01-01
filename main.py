import sys
from PySide6.QtWidgets import QApplication
import config
from lib.logger import setup_logging
from gui.main_window import MainWindow
from gui.controller import Controller

def _prepare_windows():
    """让 Windows 任务栏把本程序当成独立应用（否则源码运行时显示 Python 图标、无法固定）。"""
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("sangokvip.javscraper")
    except Exception:
        pass


def main():
    setup_logging()
    config.migrate_legacy_configs()
    _prepare_windows()
    app = QApplication(sys.argv)
    try:
        from gui.macos_accessibility import install_table_selection_fix
        install_table_selection_fix()
    except Exception as e:
        from lib.logger import get_logger
        get_logger(__name__).warning("安装 macOS 表格无障碍修复失败，已降级继续启动: %s", e)
    window = MainWindow()
    controller = Controller(window)
    window.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()

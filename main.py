# -*- coding: utf-8 -*-
"""酷我控制器入口。"""

import sys
import traceback

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from kw_gui import APP_DIR, MainWindow, ensure_console


def install_exception_hook() -> None:
    def hook(exc_type, exc, tb):
        ensure_console()
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            print(text, file=sys.stderr, flush=True)
        except Exception:
            pass
        try:
            log_dir = APP_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "uncaught.log", "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except Exception:
            pass

    sys.excepthook = hook


def main() -> None:
    install_exception_hook()
    app = QApplication(sys.argv)
    app.setApplicationName("酷我控制器")
    app.setOrganizationName("KuwoController")
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""酷我控制器：基于 PC 客户端云同步协议的歌单管理 GUI。"""

from __future__ import annotations

import csv
import ctypes
import os
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QSettings, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from kw_api import (
    AUDIO_QUALITIES,
    MV_QUALITIES,
    KwApiError,
    KwClient,
    Session,
    classify_song_name,
    load_session,
    mask_sid,
)

PROTECTED_TYPES = {
    "PC_DEFAULT",
    "MOBI_DEFAULT",
    "MYFAVORITE",
    "RADIO",
    "ORDER",
    "TAG",
    "ARTIST",
    "ALBUM",
}

TRANSFER_TARGET_TYPES = {"GENERAL", "MYFAVORITE"}

APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)


def ensure_console() -> None:
    """窗口模式下出现错误时分配控制台，把详情打印出来。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        ctypes.windll.kernel32.AllocConsole()
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
    except Exception:
        pass


class TaskThread(QThread):
    progress = Signal(str)
    done = Signal(object)
    failed = Signal(str, str)

    def __init__(self, fn: Callable[[Callable[[str], None]], object]):
        super().__init__()
        self.fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self.fn(self.progress.emit))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc), traceback.format_exc())


def localize_buttons(box: QDialogButtonBox) -> None:
    """统一对话框按钮文案，避免 Qt 默认英文。"""
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if cancel:
        cancel.setText("取消")
    ok = box.button(QDialogButtonBox.StandardButton.Ok)
    if ok and ok.text().replace("&", "").strip().lower() == "ok":
        ok.setText("确定")


class NewPlaylistDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建歌单")
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("输入歌单名称")
        form.addRow("歌单名称", self.name_edit)
        self.private_check = QCheckBox("私密歌单（不在个人主页公开）")
        self.private_check.setChecked(True)
        form.addRow("", self.private_check)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        localize_buttons(buttons)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.name_edit.setFocus()

    def values(self) -> tuple[str, bool]:
        return self.name_edit.text().strip(), self.private_check.isChecked()


class TransferDialog(QDialog):
    """复制 / 移动歌曲到目标歌单。"""

    def __init__(
        self,
        mode: str,
        source_title: str,
        selected_count: int,
        playlists: list[dict],
        source_pid: int,
        parent=None,
    ):
        super().__init__(parent)
        self.mode = mode
        is_copy = mode == "copy"
        self.setWindowTitle("复制歌曲到其他歌单" if is_copy else "移动歌曲到其他歌单")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        if is_copy:
            desc = (
                f"将选中的 {selected_count} 首歌曲复制到目标歌单。\n"
                f"源歌单「{source_title}」保持不变。"
            )
        else:
            desc = (
                f"将选中的 {selected_count} 首歌曲移动到目标歌单。\n"
                f"这些歌曲会从源歌单「{source_title}」中移除，其他歌曲不受影响。"
            )
        desc_label = QLabel(desc)
        desc_label.setWordWrap(True)
        layout.addWidget(desc_label)

        form = QFormLayout()
        self.combo = QComboBox()
        self.combo.addItem("— 请选择目标歌单 —", None)
        for p in playlists:
            if p["id"] == source_pid:
                continue
            if p["type"] not in TRANSFER_TARGET_TYPES:
                continue
            visibility = "公开" if p["ispub"] else "私密"
            self.combo.addItem(
                f"{p['title']}（{p['musicnum']} 首 · {visibility}）", p["id"]
            )
        form.addRow("目标歌单（手动选择）", self.combo)

        self.new_edit = QLineEdit()
        self.private_check = QCheckBox("新歌单设为私密")
        if is_copy:
            self.new_edit.setPlaceholderText("可选：输入新歌单名，将新建并复制到其中")
            self.private_check.setChecked(True)
            form.addRow("或新建歌单", self.new_edit)
            form.addRow("", self.private_check)
        layout.addLayout(form)

        self.confirm: Optional[QCheckBox] = None
        if is_copy:
            note = QLabel("复制不会改动源歌单；新歌会排在目标歌单最前面。")
            note.setObjectName("Muted")
            note.setWordWrap(True)
            layout.addWidget(note)
        else:
            warn = QLabel(
                "注意：移动会改变源歌单。程序会先写入目标并校验，"
                "确认目标已有这些歌曲后，才从源歌单移除。"
            )
            warn.setObjectName("WarnText")
            warn.setWordWrap(True)
            layout.addWidget(warn)
            self.confirm = QCheckBox(
                f"我确认从源歌单「{source_title}」移除这 {selected_count} 首歌曲"
            )
            layout.addWidget(self.confirm)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        localize_buttons(self.buttons)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self.combo.currentIndexChanged.connect(self._validate)
        self.new_edit.textChanged.connect(self._validate)
        if self.confirm is not None:
            self.confirm.stateChanged.connect(self._validate)
        self._validate()

    def _validate(self, *args) -> None:
        ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        if self.mode == "copy":
            valid = self.combo.currentData() is not None or bool(
                self.new_edit.text().strip()
            )
        else:
            valid = self.combo.currentData() is not None and bool(
                self.confirm and self.confirm.isChecked()
            )
        ok_button.setEnabled(valid)

    def values(self) -> tuple[Optional[int], str, bool]:
        return (
            self.combo.currentData(),
            self.new_edit.text().strip(),
            self.private_check.isChecked(),
        )


class SplitDialog(QDialog):
    def __init__(self, source_title: str, counts: dict[str, int], parent=None):
        super().__init__(parent)
        self.setWindowTitle("按语言拆分歌单（复制）")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        summary = QLabel(
            f"源歌单：{source_title}\n"
            f"中文 {counts.get('cn', 0)} 首 · 英文 {counts.get('en', 0)} 首 · "
            f"其他 {counts.get('other', 0)} 首（日文/韩文/符号名）"
        )
        summary.setObjectName("Muted")
        layout.addWidget(summary)

        intro = QLabel(
            "将按语言复制到下面三个新歌单。原歌单保持不变，拆分不会移动或删除源歌单的歌曲。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.cn_edit = QLineEdit(f"{source_title}-中文")
        self.en_edit = QLineEdit(f"{source_title}-英文")
        self.other_edit = QLineEdit(f"{source_title}-其他")
        form.addRow("中文歌曲 → 新歌单", self.cn_edit)
        form.addRow("英文歌曲 → 新歌单", self.en_edit)
        form.addRow("其他歌曲 → 新歌单", self.other_edit)
        self.private_check = QCheckBox("新歌单设为私密")
        self.private_check.setChecked(True)
        form.addRow("", self.private_check)
        layout.addLayout(form)

        note = QLabel("原歌单只读；某个分类为 0 首时会跳过对应歌单。")
        note.setObjectName("Muted")
        layout.addWidget(note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        localize_buttons(buttons)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始拆分")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str, str, bool]:
        return (
            self.cn_edit.text().strip(),
            self.en_edit.text().strip(),
            self.other_edit.text().strip(),
            self.private_check.isChecked(),
        )


class SessionDialog(QDialog):
    def __init__(self, uid: str = "", sid: str = "", prod: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("登录态 / 会话")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        note = QLabel(
            "默认从酷我 PC 客户端配置读取。客户端重新登录后 sid 会变化，"
            "请点“切换登录态”重新读取。"
        )
        note.setWordWrap(True)
        note.setObjectName("Muted")
        layout.addWidget(note)

        form = QFormLayout()
        self.uid_edit = QLineEdit(uid)
        self.sid_edit = QLineEdit(sid)
        self.sid_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.prod_edit = QLineEdit(prod or "MUSIC_9.6.0.0_UG1")
        form.addRow("UID", self.uid_edit)
        form.addRow("SID", self.sid_edit)
        form.addRow("版本", self.prod_edit)
        layout.addLayout(form)

        btn_read = QPushButton("从客户端配置读取")
        btn_read.clicked.connect(self._read_config)
        layout.addWidget(btn_read)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        localize_buttons(buttons)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _read_config(self) -> None:
        try:
            s = load_session()
            self.uid_edit.setText(s.uid)
            self.sid_edit.setText(s.sid)
            self.prod_edit.setText(s.prod)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "读取失败", str(exc))

    def values(self) -> Session:
        return Session(
            uid=self.uid_edit.text().strip(),
            sid=self.sid_edit.text().strip(),
            prod=self.prod_edit.text().strip() or "MUSIC_9.6.0.0_UG1",
        )


class DownloadDialog(QDialog):
    """下载选中歌曲：音频 / MV、音质、清晰度、保存路径。"""

    def __init__(self, songs: list[dict], parent=None):
        super().__init__(parent)
        self.songs = songs
        self.mv_count = sum(1 for s in songs if int(s.get("mv_id") or 0) > 0)
        self.setWindowTitle("下载选中歌曲")
        self.setMinimumWidth(580)
        self.settings = QSettings("KuwoController", "KuwoController")

        layout = QVBoxLayout(self)
        summary = QLabel(
            f"已选 {len(songs)} 首歌曲，其中 {self.mv_count} 首有 MV。\n"
            "音频来自酷我移动接口，MV 按清晰度单独下载。"
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)

        form = QFormLayout()
        batch = len(songs) > 1

        self.audio_check = QCheckBox("下载音频")
        self.audio_check.setChecked(True)
        self.audio_auto = QCheckBox("自动选最高可下载音质")
        self.audio_auto.setChecked(batch)
        self.audio_checks: dict[str, QCheckBox] = {}
        audio_grid = QGridLayout()
        for i, item in enumerate(AUDIO_QUALITIES):
            cb = QCheckBox(item["label"])
            cb.setChecked((not batch) and item["key"] == "320kmp3")
            self.audio_checks[item["key"]] = cb
            audio_grid.addWidget(cb, i // 2, i % 2)
        audio_box = QWidget()
        audio_layout = QVBoxLayout(audio_box)
        audio_layout.setContentsMargins(0, 0, 0, 0)
        audio_layout.setSpacing(4)
        audio_head = QHBoxLayout()
        audio_head.addWidget(self.audio_check)
        audio_head.addWidget(self.audio_auto)
        audio_head.addStretch(1)
        audio_layout.addLayout(audio_head)
        audio_layout.addLayout(audio_grid)
        form.addRow("音频", audio_box)

        self.mv_check = QCheckBox("下载 MV")
        self.mv_check.setChecked(self.mv_count > 0)
        self.mv_check.setEnabled(self.mv_count > 0)
        self.mv_auto = QCheckBox("自动选最高清晰度")
        self.mv_auto.setChecked(batch)
        self.mv_checks: dict[str, QCheckBox] = {}
        mv_grid = QGridLayout()
        for i, item in enumerate(MV_QUALITIES):
            cb = QCheckBox(item["label"])
            cb.setChecked((not batch) and item["key"] == "MP4BD")
            self.mv_checks[item["key"]] = cb
            mv_grid.addWidget(cb, i // 3, i % 3)
        mv_box = QWidget()
        mv_layout = QVBoxLayout(mv_box)
        mv_layout.setContentsMargins(0, 0, 0, 0)
        mv_layout.setSpacing(4)
        mv_head = QHBoxLayout()
        mv_head.addWidget(self.mv_check)
        mv_head.addWidget(self.mv_auto)
        mv_head.addStretch(1)
        mv_layout.addLayout(mv_head)
        mv_layout.addLayout(mv_grid)
        form.addRow("MV", mv_box)

        default_dir = self.settings.value(
            "download_dir", str(Path.home() / "Music" / "酷我下载")
        )
        self.path_edit = QLineEdit(str(default_dir))
        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(self._browse)
        path_row = QHBoxLayout()
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(btn_browse)
        form.addRow("保存到", path_row)

        self.skip_check = QCheckBox("跳过已存在的文件")
        self.skip_check.setChecked(True)
        form.addRow("", self.skip_check)

        self.mv_dedupe = QCheckBox("同名歌曲只保留最高清晰度（旧的移到 _低清晰度备份）")
        self.mv_dedupe.setChecked(True)
        form.addRow("", self.mv_dedupe)
        layout.addLayout(form)

        if self.mv_count == 0:
            note = QLabel("选中歌曲没有 MV，MV 下载已禁用。")
            note.setObjectName("Muted")
            layout.addWidget(note)
        if batch:
            tip_text = (
                "批量下载：默认每首歌自动选最高可下载音质/清晰度，"
                "同名歌曲只保留最高清晰度；取消“自动”后可以多选音质或清晰度。"
            )
        else:
            tip_text = (
                "单首下载：可以同时勾选多个音质/清晰度，"
                "或勾选“自动选最高”。"
            )
        tip = QLabel(tip_text)
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.audio_check.stateChanged.connect(self._sync_quality_controls)
        self.audio_auto.stateChanged.connect(self._sync_quality_controls)
        self.mv_check.stateChanged.connect(self._sync_quality_controls)
        self.mv_auto.stateChanged.connect(self._sync_quality_controls)
        self._sync_quality_controls()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        localize_buttons(buttons)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始下载")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "选择下载目录", self.path_edit.text() or str(Path.home())
        )
        if path:
            self.path_edit.setText(path)

    def _sync_quality_controls(self) -> None:
        audio_on = self.audio_check.isChecked()
        self.audio_auto.setEnabled(audio_on)
        for cb in self.audio_checks.values():
            cb.setEnabled(audio_on and not self.audio_auto.isChecked())
        mv_on = self.mv_check.isChecked() and self.mv_count > 0
        self.mv_auto.setEnabled(mv_on)
        for cb in self.mv_checks.values():
            cb.setEnabled(mv_on and not self.mv_auto.isChecked())
        self.mv_dedupe.setEnabled(mv_on and self.mv_auto.isChecked())

    def _accept(self) -> None:
        if not self.audio_check.isChecked() and not self.mv_check.isChecked():
            QMessageBox.warning(self, "提示", "请至少勾选“下载音频”或“下载 MV”。")
            return
        if self.mv_check.isChecked() and self.mv_count == 0:
            QMessageBox.warning(self, "提示", "选中歌曲没有 MV，请取消 MV 下载。")
            return
        if self.audio_check.isChecked() and not self.audio_auto.isChecked():
            if not any(cb.isChecked() for cb in self.audio_checks.values()):
                QMessageBox.warning(
                    self, "提示", "请至少选择一种音质，或勾选“自动选最高可下载音质”。"
                )
                return
        if self.mv_check.isChecked() and not self.mv_auto.isChecked():
            if not any(cb.isChecked() for cb in self.mv_checks.values()):
                QMessageBox.warning(
                    self, "提示", "请至少选择一种清晰度，或勾选“自动选最高清晰度”。"
                )
                return
        path = self.path_edit.text().strip()
        if not path:
            QMessageBox.warning(self, "提示", "请选择保存目录。")
            return
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "目录不可用", str(exc))
            return
        self.settings.setValue("download_dir", path)
        self.accept()

    def options(self) -> dict:
        audio_keys = []
        if self.audio_check.isChecked():
            audio_keys = (
                ["auto"]
                if self.audio_auto.isChecked()
                else [k for k, cb in self.audio_checks.items() if cb.isChecked()]
            )
        mv_keys = []
        if self.mv_check.isChecked():
            mv_keys = (
                ["auto"]
                if self.mv_auto.isChecked()
                else [k for k, cb in self.mv_checks.items() if cb.isChecked()]
            )
        return {
            "dir": self.path_edit.text().strip(),
            "audio": self.audio_check.isChecked(),
            "audio_keys": audio_keys,
            "mv": self.mv_check.isChecked(),
            "mv_keys": mv_keys,
            "mv_dedupe": self.mv_dedupe.isChecked(),
            "skip_existing": self.skip_check.isChecked(),
        }


class DownloadThread(QThread):
    progress = Signal(object)
    done = Signal(object)
    failed = Signal(str, str)

    def __init__(self, client: KwClient, songs: list[dict], options: dict):
        super().__init__()
        self.client = client
        self.songs = songs
        self.options = options
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            result = self.client.download_songs(
                self.songs,
                self.options,
                progress=self.progress.emit,
                cancel_event=self._cancel,
            )
            self.done.emit(result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc), traceback.format_exc())


class DownloadProgressDialog(QDialog):
    cancel_requested = Signal()
    log_message = Signal(str)

    def __init__(self, total_songs: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("下载进度")
        self.setMinimumWidth(680)
        self.setModal(True)
        self._finished = False
        self._current_name = ""
        self._total_songs = total_songs
        self._files_done = 0

        layout = QVBoxLayout(self)
        self.song_label = QLabel("准备下载...")
        self.song_label.setObjectName("SectionTitle")
        layout.addWidget(self.song_label)
        self.overall_label = QLabel(f"共 {total_songs} 首 · 已完成文件 0 个")
        self.overall_label.setObjectName("Muted")
        layout.addWidget(self.overall_label)
        self.file_label = QLabel("")
        self.file_label.setObjectName("Muted")
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        layout.addWidget(self.bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(400)
        self.log_view.setFixedHeight(150)
        layout.addWidget(self.log_view)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消下载")
        self.btn_cancel.setObjectName("Danger")
        self.btn_cancel.clicked.connect(self._cancel_clicked)
        btn_row.addWidget(self.btn_cancel)
        layout.addLayout(btn_row)

    @staticmethod
    def _mb(value: float) -> str:
        return f"{value / 1024 / 1024:.1f} MB"

    def log(self, message: str) -> None:
        self.log_view.appendPlainText(message)
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.log_message.emit(message)

    def _cancel_clicked(self) -> None:
        if self.btn_cancel.isEnabled():
            self.btn_cancel.setEnabled(False)
            self.btn_cancel.setText("正在取消...")
            self.log("已请求取消，等待当前文件结束...")
            self.cancel_requested.emit()

    def reject(self) -> None:
        self._cancel_clicked()

    def closeEvent(self, event) -> None:
        if self._finished:
            event.accept()
        else:
            self._cancel_clicked()
            event.ignore()

    def finish(self) -> None:
        self._finished = True
        self.accept()

    def handle_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "song_start":
            self.song_label.setText(
                f"第 {event.get('index')} / {event.get('total')} 首："
                f"{event.get('artist', '')} - {event.get('name', '')}"
            )
            self.overall_label.setText(
                f"共 {self._total_songs} 首 · 已完成文件 {self._files_done} 个"
            )
            self.log(f"开始处理：{event.get('artist', '')} - {event.get('name', '')}")
        elif kind == "file_start":
            self._current_name = event.get("name") or ""
            self.file_label.setText(f"正在下载：{self._current_name}")
            self.bar.setValue(0)
            self.log(f"开始下载：{self._current_name}")
        elif kind == "file_progress":
            total = int(event.get("total") or 0)
            done = int(event.get("done") or 0)
            speed = float(event.get("speed") or 0)
            eta = int(event.get("eta") or 0)
            eta_text = f"{eta // 60}:{eta % 60:02d}" if eta > 0 else "--:--"
            if total > 0:
                self.bar.setValue(min(100, int(done * 100 / total)))
                self.file_label.setText(
                    f"正在下载：{self._current_name}"
                    f"（{self._mb(done)} / {self._mb(total)} · "
                    f"{speed / 1024 / 1024:.2f} MB/s · 剩余 {eta_text}）"
                )
        elif kind == "file_done":
            name = event.get("name") or self._current_name
            status = event.get("status")
            if status == "skipped":
                self.log(f"跳过（已存在）：{name}")
            else:
                self.log(f"完成：{name}（{self._mb(float(event.get('size') or 0))}）")
            self._files_done += 1
            self.overall_label.setText(
                f"共 {self._total_songs} 首 · 已完成文件 {self._files_done} 个"
            )
            self.bar.setValue(100)
        elif kind == "log":
            self.log(str(event.get("message") or ""))


STYLE = """
QMainWindow, QDialog {
    background: #17181b;
    color: #e7e8ea;
}
QWidget {
    color: #e7e8ea;
    font-family: "Microsoft YaHei UI";
    font-size: 10pt;
}
QFrame#Card {
    background: #202226;
    border: 1px solid #2c2f36;
    border-radius: 10px;
}
QLabel#Title {
    font-size: 18pt;
    font-weight: 600;
    color: #ffffff;
}
QLabel#SectionTitle {
    font-size: 11.5pt;
    font-weight: 600;
    color: #f2f3f5;
}
QLabel#Muted {
    color: #8b91a0;
}
QLabel#Session {
    color: #9fe3b1;
    background: #1d2a22;
    border: 1px solid #2c4436;
    border-radius: 6px;
    padding: 5px 10px;
}
QLabel#SessionBad {
    color: #ff9aa6;
    background: #2d1f22;
    border: 1px solid #4a2d33;
    border-radius: 6px;
    padding: 5px 10px;
}
QPushButton {
    background: #2c3038;
    border: 1px solid #3a3f49;
    border-radius: 6px;
    padding: 6px 13px;
    color: #e7e8ea;
}
QPushButton:hover { background: #363b45; }
QPushButton:pressed { background: #282c33; }
QPushButton:disabled { color: #6d7280; background: #23262c; border-color: #2d3037; }
QPushButton#Primary {
    background: #3b6ef6;
    border-color: #3b6ef6;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#Primary:hover { background: #4a7cff; }
QPushButton#Danger {
    background: #352429;
    border-color: #573039;
    color: #ff9aa6;
}
QPushButton#Danger:hover { background: #452b32; }
QPushButton#Warn {
    background: #7a4a18;
    border-color: #9a5c1f;
    color: #ffe2b8;
    font-weight: 600;
}
QPushButton#Warn:hover { background: #8c561c; }
QLabel#Accent {
    color: #7fb2ff;
    font-weight: 600;
}
QLabel#WarnText {
    color: #ffb86b;
    background: #2d2418;
    border: 1px solid #4a3a22;
    border-radius: 6px;
    padding: 7px 9px;
}
QLineEdit, QComboBox {
    background: #1b1d21;
    border: 1px solid #3a3f49;
    border-radius: 6px;
    padding: 6px 9px;
    selection-background-color: #2d4f9e;
}
QLineEdit:focus, QComboBox:focus { border-color: #3b6ef6; }
QComboBox QAbstractItemView {
    background: #1b1d21;
    border: 1px solid #3a3f49;
    selection-background-color: #2d4f9e;
}
QTableWidget {
    background: #1b1d21;
    alternate-background-color: #1e2024;
    border: 1px solid #2c2f36;
    border-radius: 8px;
    gridline-color: #26292f;
    selection-background-color: #2d4f9e;
    selection-color: #ffffff;
}
QTableWidget::item { padding: 5px 7px; border: none; }
QHeaderView::section {
    background: #262930;
    color: #aab0bd;
    border: none;
    border-bottom: 1px solid #30343c;
    padding: 7px;
    font-weight: 600;
}
QPlainTextEdit {
    background: #131417;
    border: 1px solid #2c2f36;
    border-radius: 8px;
    color: #9fe3b1;
    font-family: "Consolas", "Microsoft YaHei UI";
    font-size: 9.5pt;
    padding: 4px;
}
QProgressBar {
    background: #1b1d21;
    border: 1px solid #3a3f49;
    border-radius: 6px;
    text-align: center;
    color: #e7e8ea;
    height: 18px;
}
QProgressBar::chunk {
    background: #3b6ef6;
    border-radius: 5px;
}
QScrollBar:vertical {
    background: transparent; width: 10px; margin: 0;
}
QScrollBar::handle:vertical {
    background: #3a3f49; border-radius: 5px; min-height: 24px;
}
QScrollBar::handle:vertical:hover { background: #4a5160; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal {
    background: transparent; height: 10px; margin: 0;
}
QScrollBar::handle:horizontal {
    background: #3a3f49; border-radius: 5px; min-width: 24px;
}
QCheckBox { spacing: 8px; }
QCheckBox::indicator {
    width: 15px; height: 15px;
    border: 1px solid #3a3f49; border-radius: 3px; background: #1b1d21;
}
QCheckBox::indicator:checked { background: #3b6ef6; border-color: #3b6ef6; }
QStatusBar { color: #8b91a0; }
"""


class MainWindow(QMainWindow):
    def __init__(self, auto_refresh: bool = True):
        super().__init__()
        self.client: Optional[KwClient] = None
        self.playlists: list[dict] = []
        self.current_playlist: Optional[dict] = None
        self.current_songs: list[dict] = []
        self.song_cache: dict[int, dict] = {}
        self._threads: set[TaskThread] = set()
        self._busy = False
        self._progress_dialog: Optional[QProgressDialog] = None
        self._cursor_overridden = False
        self._populating_songs = False
        self._download_thread: Optional[DownloadThread] = None
        self._download_progress: Optional[DownloadProgressDialog] = None
        self.log_dir = APP_DIR / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_dir / f"controller_{datetime.now():%Y%m%d}.log"
        self._build_ui()
        self.setStyleSheet(STYLE)
        self._load_session(quiet=True)
        self.log(f"程序启动，日志文件：{self.log_file}")
        if auto_refresh and self.client:
            QTimer.singleShot(150, self.refresh_playlists)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        self.setWindowTitle("酷我控制器")
        self.resize(1240, 790)
        self.setMinimumSize(1000, 640)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(10)

        # 顶部
        top = QFrame()
        top.setObjectName("Card")
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(16, 12, 16, 12)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("酷我控制器")
        title.setObjectName("Title")
        subtitle = QLabel("歌单管理与批量整理 · 基于 PC 客户端云同步协议")
        subtitle.setObjectName("Muted")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        top_l.addLayout(title_box)
        top_l.addStretch(1)
        self.session_label = QLabel("登录态：读取中...")
        self.session_label.setObjectName("Muted")
        top_l.addWidget(self.session_label)
        self.btn_session = QPushButton("切换登录态")
        self.btn_session.clicked.connect(self.open_session_dialog)
        self.btn_refresh_top = QPushButton("刷新歌单")
        self.btn_refresh_top.clicked.connect(lambda: self.refresh_playlists())
        top_l.addWidget(self.btn_session)
        top_l.addWidget(self.btn_refresh_top)
        root.addWidget(top)

        # 主体
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # 左：歌单
        left = QFrame()
        left.setObjectName("Card")
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(12, 12, 12, 12)
        left_l.setSpacing(8)
        left_head = QHBoxLayout()
        left_title = QLabel("我的歌单")
        left_title.setObjectName("SectionTitle")
        self.playlist_count_label = QLabel("0 个歌单")
        self.playlist_count_label.setObjectName("Muted")
        left_head.addWidget(left_title)
        left_head.addWidget(self.playlist_count_label)
        left_head.addStretch(1)
        self.btn_new = QPushButton("新建歌单")
        self.btn_new.setObjectName("Primary")
        self.btn_new.clicked.connect(self.new_playlist)
        self.btn_del = QPushButton("删除歌单")
        self.btn_del.setObjectName("Danger")
        self.btn_del.clicked.connect(self.delete_playlist)
        left_head.addWidget(self.btn_new)
        left_head.addWidget(self.btn_del)
        left_l.addLayout(left_head)

        self.playlist_table = QTableWidget(0, 3)
        self.playlist_table.setHorizontalHeaderLabels(["歌单名称", "歌曲数", "可见性"])
        self.playlist_table.verticalHeader().setVisible(False)
        self.playlist_table.setShowGrid(False)
        self.playlist_table.setAlternatingRowColors(True)
        self.playlist_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.playlist_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.playlist_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        header = self.playlist_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.playlist_table.itemSelectionChanged.connect(self.on_playlist_selected)
        left_l.addWidget(self.playlist_table, 1)

        # 右：歌曲
        right = QFrame()
        right.setObjectName("Card")
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(12, 12, 12, 12)
        right_l.setSpacing(8)
        right_head = QHBoxLayout()
        self.song_title = QLabel("歌曲列表")
        self.song_title.setObjectName("SectionTitle")
        self.song_source_label = QLabel("来源：未选择")
        self.song_source_label.setObjectName("Muted")
        self.song_count_label = QLabel("共 0 首")
        self.song_count_label.setObjectName("Muted")
        right_head.addWidget(self.song_title)
        right_head.addWidget(self.song_source_label)
        right_head.addWidget(self.song_count_label)
        right_head.addStretch(1)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("搜索歌曲名或歌手")
        self.filter_edit.setFixedWidth(230)
        self.filter_edit.textChanged.connect(self.apply_filter)
        right_head.addWidget(self.filter_edit)
        right_l.addLayout(right_head)

        select_row = QHBoxLayout()
        self.selection_label = QLabel("已勾选 0 首")
        self.selection_label.setObjectName("Accent")
        self.btn_select_visible = QPushButton("全选当前列表")
        self.btn_select_visible.clicked.connect(lambda: self.set_visible_checked(True))
        self.btn_clear_checked = QPushButton("清空勾选")
        self.btn_clear_checked.clicked.connect(self.clear_checked)
        select_row.addWidget(self.selection_label)
        select_row.addWidget(self.btn_select_visible)
        select_row.addWidget(self.btn_clear_checked)
        select_row.addStretch(1)
        right_l.addLayout(select_row)

        self.song_table = QTableWidget(0, 4)
        self.song_table.setHorizontalHeaderLabels(["选择", "歌曲名", "歌手", "歌曲ID"])
        self.song_table.verticalHeader().setVisible(False)
        self.song_table.setShowGrid(False)
        self.song_table.setAlternatingRowColors(True)
        self.song_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.song_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.song_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        sheader = self.song_table.horizontalHeader()
        sheader.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.song_table.setColumnWidth(0, 58)
        sheader.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        sheader.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        sheader.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.song_table.itemChanged.connect(self._on_song_item_changed)
        right_l.addWidget(self.song_table, 1)

        hint = QLabel(
            "勾选歌曲后可下载或整理：下载 = 保存音频/MV 到本地；"
            "复制 = 目标歌单新增，源歌单不变；移动 = 先写入目标并校验，再从源歌单移除。"
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        right_l.addWidget(hint)

        action_row = QHBoxLayout()
        action_row.addStretch(1)
        self.btn_download = QPushButton("下载选中")
        self.btn_download.setObjectName("Primary")
        self.btn_download.clicked.connect(self.download_checked_songs)
        self.btn_copy = QPushButton("复制到其他歌单")
        self.btn_copy.clicked.connect(self.copy_checked_to_playlist)
        self.btn_move = QPushButton("移动到其他歌单")
        self.btn_move.setObjectName("Warn")
        self.btn_move.clicked.connect(self.move_checked_to_playlist)
        self.btn_split = QPushButton("按语言拆分")
        self.btn_split.clicked.connect(self.split_current_playlist)
        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.clicked.connect(self.export_current_playlist)
        action_row.addWidget(self.btn_download)
        action_row.addWidget(self.btn_copy)
        action_row.addWidget(self.btn_move)
        action_row.addWidget(self.btn_split)
        action_row.addWidget(self.btn_export)
        right_l.addLayout(action_row)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([430, 780])
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        # 日志
        log_card = QFrame()
        log_card.setObjectName("Card")
        log_l = QVBoxLayout(log_card)
        log_l.setContentsMargins(12, 10, 12, 10)
        log_l.setSpacing(6)
        log_head = QHBoxLayout()
        log_title = QLabel("运行日志")
        log_title.setObjectName("SectionTitle")
        log_title.setToolTip(str(self.log_file))
        log_head.addWidget(log_title)
        log_head.addStretch(1)
        btn_log = QPushButton("打开日志")
        btn_log.clicked.connect(self.open_log_file)
        log_head.addWidget(btn_log)
        btn_clear = QPushButton("清空")
        btn_clear.clicked.connect(lambda: self.log_view.clear())
        log_head.addWidget(btn_clear)
        log_l.addLayout(log_head)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(800)
        self.log_view.setFixedHeight(132)
        log_l.addWidget(self.log_view)
        root.addWidget(log_card)

        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

        self._action_buttons = [
            self.btn_new,
            self.btn_del,
            self.btn_download,
            self.btn_copy,
            self.btn_move,
            self.btn_split,
            self.btn_export,
            self.btn_select_visible,
            self.btn_clear_checked,
            self.btn_refresh_top,
            self.btn_session,
        ]

    # ---------- 基础设施 ----------
    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.log_view.appendPlainText(line)
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())
        try:
            with open(self.log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    def write_log_detail(self, text: str) -> None:
        try:
            with open(self.log_file, "a", encoding="utf-8") as fh:
                fh.write((text or "").rstrip() + "\n")
        except Exception:
            pass

    def report_error(self, context: str, message: str, detail: str) -> None:
        ensure_console()
        full = f"[ERROR] {context}: {message}\n{detail}"
        try:
            print(full, file=sys.stderr, flush=True)
        except Exception:
            pass
        self.log(f"错误：{context}：{message}")
        self.write_log_detail(full)

    def open_log_file(self) -> None:
        try:
            if not self.log_file.exists():
                self.write_log_detail("")
            os.startfile(str(self.log_file))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "打开日志失败", str(exc))

    def _load_session(self, quiet: bool = False) -> bool:
        try:
            session = load_session()
            self.client = KwClient(session)
            self.session_label.setText(
                f"UID {session.uid} · SID {session.masked_sid} · {session.prod}"
            )
            self.session_label.setObjectName("Session")
            self.session_label.style().unpolish(self.session_label)
            self.session_label.style().polish(self.session_label)
            self.log(f"登录态已读取：UID {session.uid}，SID {session.masked_sid}")
            return True
        except Exception as exc:  # noqa: BLE001
            self.client = None
            self.session_label.setText("登录态：未找到")
            self.session_label.setObjectName("SessionBad")
            self.session_label.style().unpolish(self.session_label)
            self.session_label.style().polish(self.session_label)
            self.log(f"读取登录态失败：{exc}")
            self.write_log_detail(traceback.format_exc())
            if not quiet:
                QMessageBox.warning(self, "登录态", str(exc))
            return False

    def _require_client(self) -> bool:
        if self.client:
            return True
        QMessageBox.warning(
            self, "缺少登录态", "请先点右上角“切换登录态”，从客户端配置读取或手动填写 UID / SID。"
        )
        return False

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        for btn in self._action_buttons:
            btn.setEnabled(not busy)
        self.playlist_table.setEnabled(not busy)
        self.song_table.setEnabled(not busy)
        if busy:
            self.statusBar().showMessage(text or "处理中...")
            if not self._cursor_overridden:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                self._cursor_overridden = True
        else:
            self.statusBar().showMessage("就绪")
            if self._cursor_overridden:
                QApplication.restoreOverrideCursor()
                self._cursor_overridden = False

    def _run(
        self,
        fn: Callable[[Callable[[str], None]], object],
        on_done: Callable[[object], None],
        busy_text: str,
        on_progress: Optional[Callable[[str], None]] = None,
    ) -> None:
        if self._busy:
            return
        self._set_busy(True, busy_text)
        self.log(f"开始：{busy_text}")
        thread = TaskThread(fn)
        self._threads.add(thread)

        def finish(result: object) -> None:
            self._set_busy(False)
            self.log(f"完成：{busy_text}")
            if self._progress_dialog:
                self._progress_dialog.close()
                self._progress_dialog = None
            try:
                on_done(result)
            except Exception as exc:  # noqa: BLE001
                self.report_error("处理结果失败", str(exc), traceback.format_exc())
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Critical)
                box.setWindowTitle("错误")
                box.setText(str(exc))
                box.setDetailedText(traceback.format_exc())
                box.exec()

        def fail(message: str, detail: str) -> None:
            self._set_busy(False)
            if self._progress_dialog:
                self._progress_dialog.close()
                self._progress_dialog = None
            self.report_error("操作失败", message, detail)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("操作失败")
            box.setText(message)
            box.setDetailedText(detail)
            box.exec()

        thread.done.connect(finish)
        thread.failed.connect(fail)
        if on_progress:
            thread.progress.connect(on_progress)
        thread.finished.connect(lambda t=thread: self._threads.discard(t))
        thread.start()

    def _selected_playlist(self) -> Optional[dict]:
        row = self.playlist_table.currentRow()
        if row < 0:
            return None
        item = self.playlist_table.item(row, 0)
        if not item:
            return None
        pid = item.data(Qt.ItemDataRole.UserRole)
        for p in self.playlists:
            if p["id"] == pid:
                return p
        return None

    # ---------- 歌单列表 ----------
    def refresh_playlists(self, select_pid: Optional[int] = None) -> None:
        if not self._require_client():
            return
        keep = select_pid
        if keep is None and self.current_playlist:
            keep = self.current_playlist["id"]
        self._run(
            lambda progress: self.client.list_playlists(),
            lambda data: self._on_playlists(data, keep),
            "刷新歌单列表...",
        )

    def _on_playlists(self, data: list[dict], select_pid: Optional[int]) -> None:
        self.playlists = list(data or [])
        self.playlist_table.setUpdatesEnabled(False)
        self.playlist_table.setRowCount(0)
        target_row = -1
        for row, p in enumerate(self.playlists):
            self.playlist_table.insertRow(row)
            name_item = QTableWidgetItem(p["title"])
            name_item.setData(Qt.ItemDataRole.UserRole, p["id"])
            name_item.setToolTip(p["title"])
            count_item = QTableWidgetItem(str(p["musicnum"]))
            count_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            attr = "公开" if p["ispub"] else "私密"
            attr_item = QTableWidgetItem(attr)
            attr_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            attr_item.setForeground(QColor("#7fd18b" if p["ispub"] else "#8b91a0"))
            self.playlist_table.setItem(row, 0, name_item)
            self.playlist_table.setItem(row, 1, count_item)
            self.playlist_table.setItem(row, 2, attr_item)
            self.playlist_table.setRowHeight(row, 34)
            if p["id"] == select_pid:
                target_row = row
        self.playlist_table.setUpdatesEnabled(True)
        self.playlist_count_label.setText(f"{len(self.playlists)} 个歌单")
        self.log(f"歌单列表已刷新：{len(self.playlists)} 个")

        if target_row >= 0:
            self.playlist_table.selectRow(target_row)
        elif self.playlists:
            self.playlist_table.selectRow(0)
        else:
            self.current_playlist = None
            self.current_songs = []
            self.song_table.setRowCount(0)
            self.song_title.setText("歌曲列表")
            self.song_source_label.setText("来源：未选择")
            self.song_count_label.setText("共 0 首")
            self.selection_label.setText("已勾选 0 首")

    def on_playlist_selected(self) -> None:
        p = self._selected_playlist()
        if not p:
            return
        if (
            self.current_playlist
            and self.current_playlist["id"] == p["id"]
            and self.current_songs
            and p["id"] in self.song_cache
        ):
            return
        if p["id"] in self.song_cache:
            self._display_playlist(self.song_cache[p["id"]])
            return
        self.song_title.setText("歌曲列表")
        self.song_source_label.setText(f"来源：{p['title']}")
        self.song_count_label.setText("加载中...")
        self.selection_label.setText("已勾选 0 首")
        self.song_table.setRowCount(0)
        pid = p["id"]
        self._run(
            lambda progress: self.client.get_playlist(pid),
            self._on_playlist_loaded,
            f"读取歌单「{p['title']}」...",
        )

    def _on_playlist_loaded(self, info: dict) -> None:
        self.song_cache[info["id"]] = info
        self._display_playlist(info)

    def _display_playlist(self, info: dict) -> None:
        self.current_playlist = info
        self.current_songs = list(info.get("songs") or [])
        title = info.get("title") or next(
            (p["title"] for p in self.playlists if p["id"] == info.get("id")), ""
        )
        self.song_title.setText("歌曲列表")
        self.song_source_label.setText(f"来源：{title or '未命名歌单'}")
        self.song_count_label.setText(f"共 {len(self.current_songs)} 首")

        self._populating_songs = True
        self.song_table.setUpdatesEnabled(False)
        self.song_table.setRowCount(0)
        for row, song in enumerate(self.current_songs):
            self.song_table.insertRow(row)
            check_item = QTableWidgetItem()
            check_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
            )
            check_item.setCheckState(Qt.CheckState.Unchecked)
            check_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            name_item = QTableWidgetItem(song["name"])
            name_item.setData(Qt.ItemDataRole.UserRole, song["id"])
            name_item.setToolTip(song["name"])
            artist_item = QTableWidgetItem(song["artist"])
            artist_item.setToolTip(song["artist"])
            id_item = QTableWidgetItem(str(song["id"]))
            id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            id_item.setForeground(QColor("#8b91a0"))
            self.song_table.setItem(row, 0, check_item)
            self.song_table.setItem(row, 1, name_item)
            self.song_table.setItem(row, 2, artist_item)
            self.song_table.setItem(row, 3, id_item)
            self.song_table.setRowHeight(row, 30)
        self.song_table.setUpdatesEnabled(True)
        self._populating_songs = False
        self.apply_filter()
        self.update_selection_label()
        self.log(f"已加载「{title}」：{len(self.current_songs)} 首")

    def _on_song_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_songs or item.column() != 0:
            return
        self.update_selection_label()

    def checked_ids(self) -> list[int]:
        ids: list[int] = []
        for row in range(self.song_table.rowCount()):
            check_item = self.song_table.item(row, 0)
            name_item = self.song_table.item(row, 1)
            if (
                check_item
                and name_item
                and check_item.checkState() == Qt.CheckState.Checked
            ):
                ids.append(int(name_item.data(Qt.ItemDataRole.UserRole)))
        return ids

    def update_selection_label(self) -> None:
        self.selection_label.setText(f"已勾选 {len(self.checked_ids())} 首")

    def set_visible_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._populating_songs = True
        for row in range(self.song_table.rowCount()):
            if self.song_table.isRowHidden(row):
                continue
            item = self.song_table.item(row, 0)
            if item:
                item.setCheckState(state)
        self._populating_songs = False
        self.update_selection_label()

    def clear_checked(self) -> None:
        self._populating_songs = True
        for row in range(self.song_table.rowCount()):
            item = self.song_table.item(row, 0)
            if item:
                item.setCheckState(Qt.CheckState.Unchecked)
        self._populating_songs = False
        self.update_selection_label()

    def apply_filter(self) -> None:
        text = self.filter_edit.text().strip().lower()
        visible = 0
        for row in range(self.song_table.rowCount()):
            name_item = self.song_table.item(row, 1)
            artist_item = self.song_table.item(row, 2)
            haystack = ""
            if name_item:
                haystack += name_item.text().lower()
            if artist_item:
                haystack += " " + artist_item.text().lower()
            matched = (not text) or (text in haystack)
            self.song_table.setRowHidden(row, not matched)
            if matched:
                visible += 1
        total = len(self.current_songs)
        if total:
            if text:
                self.song_count_label.setText(f"显示 {visible} / 共 {total} 首")
            else:
                self.song_count_label.setText(f"共 {total} 首")
        else:
            self.song_count_label.setText("共 0 首")

    # ---------- 新建 / 删除 ----------
    def new_playlist(self) -> None:
        if not self._require_client():
            return
        dlg = NewPlaylistDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, private = dlg.values()
        if not name:
            QMessageBox.warning(self, "提示", "歌单名不能为空。")
            return
        self._run(
            lambda progress: self.client.create_playlist(name, private),
            lambda pid: self._on_created(pid),
            f"新建歌单「{name}」...",
        )

    def _on_created(self, pid: int) -> None:
        self.log(f"新建歌单成功：pid={pid}")
        self.song_cache.clear()
        self.refresh_playlists(select_pid=int(pid))

    def delete_playlist(self) -> None:
        if not self._require_client():
            return
        p = self._selected_playlist()
        if not p:
            QMessageBox.information(self, "提示", "请先选择一个歌单。")
            return
        if p["type"] in PROTECTED_TYPES:
            QMessageBox.warning(
                self, "不允许删除", f"「{p['title']}」是系统歌单（{p['type']}），已保护。"
            )
            return
        if p["type"] != "GENERAL":
            QMessageBox.warning(
                self, "不允许删除", f"该歌单类型为 {p['type']}，为避免误删已阻止。"
            )
            return
        confirm = QMessageBox.question(
            self,
            "确认删除歌单",
            f"确定删除歌单「{p['title']}」（pid={p['id']}，{p['musicnum']} 首）？\n"
            "只删除歌单本身，不会删除任何音频文件；删除后无法恢复。",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        pid = p["id"]
        self._run(
            lambda progress: self.client.delete_playlists([pid]),
            lambda _: self._on_deleted(pid, p["title"]),
            f"删除歌单「{p['title']}」...",
        )

    def _on_deleted(self, pid: int, title: str) -> None:
        self.log(f"已删除歌单「{title}」pid={pid}")
        self.song_cache.pop(pid, None)
        if self.current_playlist and self.current_playlist["id"] == pid:
            self.current_playlist = None
            self.current_songs = []
            self.song_table.setRowCount(0)
            self.song_title.setText("歌曲列表")
            self.song_source_label.setText("来源：未选择")
            self.song_count_label.setText("共 0 首")
            self.selection_label.setText("已勾选 0 首")
        self.refresh_playlists()

    # ---------- 下载 ----------
    def download_checked_songs(self) -> None:
        if not self._require_client():
            return
        if not self.current_playlist:
            QMessageBox.information(self, "提示", "请先加载一个歌单。")
            return
        ids = set(self.checked_ids())
        if not ids:
            QMessageBox.information(self, "提示", "请先勾选要下载的歌曲。")
            return
        songs = [s for s in self.current_songs if int(s["id"]) in ids]
        dlg = DownloadDialog(songs, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        options = dlg.options()
        self._start_download(songs, options)

    def _start_download(self, songs: list[dict], options: dict) -> None:
        self._set_busy(True, f"下载 {len(songs)} 首...")
        self.log(f"开始：下载 {len(songs)} 首，目录 {options.get('dir')}")
        self.log(
            f"下载选项：音频={options.get('audio')} {options.get('audio_keys')}；"
            f"MV={options.get('mv')} {options.get('mv_keys')}；"
            f"同名只留最高={options.get('mv_dedupe')}；"
            f"跳过已存在={options.get('skip_existing')}"
        )
        progress = DownloadProgressDialog(len(songs), self)
        thread = DownloadThread(self.client, songs, options)
        self._download_thread = thread
        self._download_progress = progress
        thread.progress.connect(progress.handle_event)
        progress.log_message.connect(self.log)
        progress.cancel_requested.connect(thread.cancel)
        thread.done.connect(self._on_download_done)
        thread.failed.connect(self._on_download_failed)
        thread.finished.connect(lambda t=thread: self._threads.discard(t))
        self._threads.add(thread)
        progress.show()
        thread.start()

    def _on_download_done(self, result: dict) -> None:
        if self._download_progress:
            self._download_progress.finish()
            self._download_progress = None
        self._set_busy(False)
        self._download_thread = None
        ok = int(result.get("ok") or 0)
        skipped = int(result.get("skipped") or 0)
        failed = int(result.get("failed") or 0)
        audio = int(result.get("audio_ok") or 0)
        mv = int(result.get("mv_ok") or 0)
        total_bytes = int(result.get("total_bytes") or 0)
        elapsed = float(result.get("elapsed") or 0)
        avg_speed = float(result.get("avg_speed") or 0)
        folder = result.get("dir") or ""
        cancelled = bool(result.get("cancelled"))
        if total_bytes >= 1024 * 1024 * 1024:
            size_text = f"{total_bytes / 1024 / 1024 / 1024:.2f} GB"
        else:
            size_text = f"{total_bytes / 1024 / 1024:.1f} MB"
        time_text = f"{int(elapsed // 60)} 分 {int(elapsed % 60)} 秒"
        self.log(
            f"下载{'已取消' if cancelled else '完成'}：成功 {ok}（音频 {audio} / MV {mv}），"
            f"跳过 {skipped}，失败 {failed}，总大小 {size_text}，用时 {time_text}，"
            f"平均 {avg_speed:.2f} MB/s，目录 {folder}"
        )
        for err in result.get("errors") or []:
            self.log("  " + str(err))
        if failed:
            self.report_error(
                "下载部分失败",
                f"{failed} 个文件失败",
                "\n".join(str(e) for e in (result.get("errors") or [])),
            )
        if cancelled:
            QMessageBox.information(
                self, "下载已取消", f"已下载 {ok} 个，跳过 {skipped} 个，失败 {failed} 个。"
            )
            return
        box = QMessageBox(self)
        box.setWindowTitle("下载完成")
        box.setText(
            f"成功 {ok} 个（音频 {audio} / MV {mv}），跳过 {skipped} 个，失败 {failed} 个。\n"
            f"总大小 {size_text}，用时 {time_text}，平均 {avg_speed:.2f} MB/s。\n"
            f"保存到：{folder}"
        )
        if result.get("errors"):
            box.setDetailedText("\n".join(str(e) for e in result["errors"]))
        open_btn = box.addButton("打开下载目录", QMessageBox.ButtonRole.ActionRole)
        box.addButton("关闭", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() is open_btn and folder:
            try:
                os.startfile(folder)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, "打开目录失败", str(exc))

    def _on_download_failed(self, message: str, detail: str) -> None:
        if self._download_progress:
            self._download_progress.finish()
            self._download_progress = None
        self._set_busy(False)
        self._download_thread = None
        self.report_error("下载失败", message, detail)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("下载失败")
        box.setText(message)
        box.setDetailedText(detail)
        box.exec()

    # ---------- 复制 / 移动 ----------
    def copy_checked_to_playlist(self) -> None:
        if not self._require_client():
            return
        if not self.current_playlist:
            QMessageBox.information(self, "提示", "请先加载一个歌单。")
            return
        ids = self.checked_ids()
        if not ids:
            QMessageBox.information(self, "提示", "请先勾选要复制的歌曲。")
            return

        source = self.current_playlist
        dlg = TransferDialog(
            "copy", source["title"], len(ids), self.playlists, source["id"], self
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        target_pid, new_name, private = dlg.values()

        def task(progress):
            pid = int(target_pid) if target_pid else 0
            title = ""
            if new_name:
                progress(f"新建歌单「{new_name}」...")
                pid = self.client.create_playlist(new_name, private)
                title = new_name
            if not pid:
                raise KwApiError(603, "没有目标歌单")
            if not title:
                title = next(
                    (p["title"] for p in self.playlists if p["id"] == pid),
                    f"pid={pid}",
                )
            progress(f"复制 {len(ids)} 首到「{title}」...")
            self.client.add_songs_batched(
                pid, ids, batch_size=100, reverse_batches=True, progress=progress
            )
            return {"pid": pid, "count": len(ids), "title": title, "source": source["title"]}

        self._run(task, self._on_copy_done, "复制歌曲...")

    def _on_copy_done(self, result: dict) -> None:
        self.log(
            f"已复制 {result['count']} 首：「{result['source']}」→「{result['title']}」"
            "（源歌单未修改）"
        )
        self.song_cache.pop(result["pid"], None)
        self.refresh_playlists()

    def move_checked_to_playlist(self) -> None:
        if not self._require_client():
            return
        if not self.current_playlist:
            QMessageBox.information(self, "提示", "请先加载一个歌单。")
            return
        ids = self.checked_ids()
        if not ids:
            QMessageBox.information(self, "提示", "请先勾选要移动的歌曲。")
            return
        source = self.current_playlist
        source_meta = next(
            (p for p in self.playlists if p["id"] == source["id"]), None
        )
        if source_meta and source_meta["type"] in PROTECTED_TYPES:
            QMessageBox.warning(
                self,
                "源歌单受保护",
                f"「{source_meta['title']}」是系统歌单（{source_meta['type']}），"
                "不能从中移动歌曲。请选择自建歌单作为源。",
            )
            return
        targets = [
            p
            for p in self.playlists
            if p["id"] != source["id"] and p["type"] in TRANSFER_TARGET_TYPES
        ]
        if not targets:
            QMessageBox.warning(
                self, "没有目标歌单", "至少需要另一个可写入的自建歌单才能移动。"
            )
            return

        dlg = TransferDialog(
            "move", source["title"], len(ids), self.playlists, source["id"], self
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        target_pid, _, _ = dlg.values()
        if not target_pid:
            return
        target_title = next(
            (p["title"] for p in self.playlists if p["id"] == target_pid),
            f"pid={target_pid}",
        )

        progress = QProgressDialog("准备移动...", None, 0, 0, self)
        progress.setWindowTitle("移动歌曲")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setCancelButton(None)
        progress.show()
        self._progress_dialog = progress

        def task(emit):
            emit(f"移动 {len(ids)} 首：「{source['title']}」→「{target_title}」")
            result = self.client.move_songs(
                source["id"], int(target_pid), ids, batch_size=100, progress=emit
            )
            result.update(
                {
                    "source": source["title"],
                    "target": target_title,
                    "target_pid": int(target_pid),
                }
            )
            return result

        self._run(
            task,
            self._on_move_done,
            "移动歌曲...",
            on_progress=progress.setLabelText,
        )

    def _on_move_done(self, result: dict) -> None:
        self.log(
            f"已移动 {result['moved']} 首：「{result['source']}」→「{result['target']}」；"
            f"源歌单剩余 {result['source_remaining']} 首"
        )
        source_pid = self.current_playlist["id"] if self.current_playlist else None
        self.song_cache.pop(result["target_pid"], None)
        if source_pid:
            self.song_cache.pop(source_pid, None)
            self.refresh_playlists(select_pid=source_pid)
        else:
            self.refresh_playlists()

    def refresh_current_playlist(self) -> None:
        if not self.current_playlist:
            return
        pid = self.current_playlist["id"]
        self.song_cache.pop(pid, None)
        self._run(
            lambda progress: self.client.get_playlist(pid),
            self._on_playlist_loaded,
            "刷新当前歌单...",
        )

    # ---------- 拆分 ----------
    def split_current_playlist(self) -> None:
        if not self._require_client():
            return
        if not self.current_playlist or not self.current_songs:
            QMessageBox.information(self, "提示", "请先加载一个有歌曲的歌单。")
            return
        counts = {"cn": 0, "en": 0, "other": 0}
        for song in self.current_songs:
            counts[classify_song_name(song["name"])] += 1

        dlg = SplitDialog(self.current_playlist["title"], counts, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        cn_name, en_name, other_name, private = dlg.values()
        if not cn_name or not en_name or not other_name:
            QMessageBox.warning(self, "提示", "三个歌单名都不能为空。")
            return

        source_pid = self.current_playlist["id"]
        progress = QProgressDialog("准备拆分...", None, 0, 0, self)
        progress.setWindowTitle("按语言拆分（复制）")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setCancelButton(None)
        progress.show()
        self._progress_dialog = progress

        def task(emit):
            return self.client.split_playlist(
                source_pid,
                cn_name,
                en_name,
                other_name,
                private=private,
                batch_size=100,
                progress=emit,
            )

        self._run(
            task,
            self._on_split_done,
            "按语言拆分歌单...",
            on_progress=progress.setLabelText,
        )

    def _on_split_done(self, result: dict) -> None:
        self.log(
            f"拆分完成（复制，原歌单未修改）：源「{result['source_title']}」"
            f"{result['source_count']} 首，中文 {result['groups']['cn']}，"
            f"英文 {result['groups']['en']}，其他 {result['groups']['other']}"
        )
        for item in result["created"]:
            if item.get("skipped"):
                self.log(f"  「{item['title']}」跳过（0 首）")
            else:
                self.log(
                    f"  「{item['title']}」pid={item['pid']} 期望 {item['expected']}，"
                    f"实际 {item['actual']}，缺失 {item['missing']}，多余 {item['extra']}"
                )
        self.song_cache.clear()
        last_pid = next(
            (item["pid"] for item in result["created"] if not item.get("skipped")), None
        )
        self.refresh_playlists(select_pid=last_pid)

    # ---------- 导出 ----------
    def export_current_playlist(self) -> None:
        if not self.current_playlist or not self.current_songs:
            QMessageBox.information(self, "提示", "请先加载一个有歌曲的歌单。")
            return
        default_name = f"{self.current_playlist['title']}.csv"
        desktop = Path.home() / "Desktop"
        if not desktop.exists():
            desktop = Path(__file__).resolve().parent
        path, _ = QFileDialog.getSaveFileName(
            self, "导出歌单", str(desktop / default_name), "CSV 文件 (*.csv)"
        )
        if not path:
            return
        self.log(f"开始：导出 {len(self.current_songs)} 首到 {path}")
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["歌曲名", "歌手", "歌曲ID", "专辑"])
                for song in self.current_songs:
                    writer.writerow(
                        [song["name"], song["artist"], song["id"], song["album"]]
                    )
            self.log(f"已导出 {len(self.current_songs)} 首到 {path}")
            self.statusBar().showMessage(f"已导出：{path}", 5000)
        except Exception as exc:  # noqa: BLE001
            self.report_error("导出失败", str(exc), traceback.format_exc())
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("导出失败")
            box.setText(str(exc))
            box.setDetailedText(traceback.format_exc())
            box.exec()

    # ---------- 会话对话框 ----------
    def open_session_dialog(self) -> None:
        if self.client:
            s = self.client.session
            dlg = SessionDialog(s.uid, s.sid, s.prod, self)
        else:
            dlg = SessionDialog(parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        s = dlg.values()
        if not s.uid or not s.sid:
            QMessageBox.warning(self, "提示", "UID 和 SID 都不能为空。")
            return
        self.client = KwClient(s)
        self.session_label.setText(f"UID {s.uid} · SID {mask_sid(s.sid)} · {s.prod}")
        self.session_label.setObjectName("Session")
        self.session_label.style().unpolish(self.session_label)
        self.session_label.style().polish(self.session_label)
        self.log(f"已切换登录态：UID {s.uid}，SID {mask_sid(s.sid)}")
        self.song_cache.clear()
        self.refresh_playlists()


def main() -> None:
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

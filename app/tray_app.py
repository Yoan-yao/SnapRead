"""系统托盘主控制器：串联快捷键、截图标注、原位翻译、划词直读/翻译与设置面板。"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image
from PySide6.QtCore import QObject, QPoint, QRect, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QSystemTrayIcon

from .autostart import sync_autostart_command_if_enabled
from .config import AppConfig, HOTKEY_LABELS
from .hotkeys import HotkeyManager
from .inplace_viewer import InPlaceViewer
from .main_window import MainWindow
from .ocr_engine import OcrEngine
from .ocr_text_popup import OcrTextPopup
from .paths import APP_ROOT, RECORDINGS_DIR, SCREENSHOTS_DIR, ensure_dirs
from .popup_bubble import PopupBubble
from .screen_recorder import RecordDonePopup, RegionRecorderSession
from .screenshot_overlay import ScreenshotOverlay
from .selection import capture_selected_text
from .settings_dialog import SettingsDialog
from .sfx import play_sfx, prewarm_sfx
from .translator import TranslatorEngine
from .tts_engine import TtsEngine

logger = logging.getLogger(__name__)


def _create_tray_icon() -> QIcon:
    for cand in (APP_ROOT / "assets" / "icon.ico", APP_ROOT / "_internal" / "assets" / "icon.ico"):
        if cand.exists():
            icon = QIcon(str(cand))
            if not icon.isNull():
                return icon

    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#2563EB"))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)

    font = QFont("Microsoft YaHei UI", 28, QFont.Weight.Bold)
    p.setFont(font)
    p.setPen(QColor("#FFFFFF"))
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "译")
    p.end()
    return QIcon(pm)


class _OcrSpeakWorker(QThread):
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, image: Image.Image, ocr_engine: OcrEngine, merge: bool) -> None:
        super().__init__()
        self._image = image
        self._ocr = ocr_engine
        self._merge = merge

    def run(self) -> None:
        try:
            blocks = self._ocr.recognize(self._image, merge=self._merge)
            text = self._ocr.join_all_text(blocks).strip()
            if not text:
                self.failed.emit("截图区域未识别到文字")
                return
            self.done.emit(text)
        except Exception as exc:
            logger.exception("截图识字朗读失败")
            self.failed.emit(str(exc))


class SnapReadApp(QObject):
    """应用总控。"""

    def __init__(
        self,
        qt_app: QApplication,
        show_main_window: bool = True,
        release_mutex_cb: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._app = qt_app
        self._app.setQuitOnLastWindowClosed(False)
        self._release_mutex_cb = release_mutex_cb
        self._quitting = False

        self._cfg = AppConfig.load()
        self._ocr = OcrEngine()
        self._translator = TranslatorEngine()
        self._tts = TtsEngine()
        self._hotkeys = HotkeyManager(self._app)
        self._hotkeys.triggered.connect(self._on_hotkey)

        self._overlay: ScreenshotOverlay | None = None
        self._recorder: RegionRecorderSession | None = None
        self._record_popups: list[RecordDonePopup] = []
        self._inplace_viewers: list[InPlaceViewer] = []
        self._ocr_speak_worker: _OcrSpeakWorker | None = None
        self._last_spoken_selection: str = ""
        self._settings_dlg: SettingsDialog | None = None

        self._bubble = PopupBubble(self._translator, self._tts, self._cfg)
        self._ocr_popup = OcrTextPopup(self._ocr, self._tts, self._cfg)
        self._ocr_popup.translate_requested.connect(self._bubble.show_for_text)
        self._ocr_popup.background_copied.connect(self._on_ocr_background_copied)
        self._main_win = MainWindow(self._translator, self._tts, self._cfg)
        self._main_win.open_settings_requested.connect(self.open_settings)
        self._main_win.start_screenshot_requested.connect(self.start_screenshot)

        app_icon = _create_tray_icon()
        self._app.setWindowIcon(app_icon)
        self._tray = QSystemTrayIcon(app_icon, self)
        self._tray.setToolTip("SnapRead - 截图 · 原位翻译 · 朗读")
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.messageClicked.connect(self._on_tray_message_clicked)
        self._pending_open_settings_on_click = False

        self._tts.error_occurred.connect(
            lambda msg: self._notify("朗读提示", msg, open_settings=False)
        )

        self._apply_hotkeys_and_refresh_menu(notify_conflicts=True)
        self._tray.show()
        sync_autostart_command_if_enabled()
        if show_main_window:
            self.toggle_main_window()
        # 启动后预热轻音效与离线 OCR 模型
        QTimer.singleShot(400, prewarm_sfx)
        QTimer.singleShot(1200, self._ocr.prewarm)

    def _notify(self, title: str, msg: str, open_settings: bool = False) -> None:
        self._pending_open_settings_on_click = open_settings
        icon = (
            QSystemTrayIcon.MessageIcon.Warning
            if open_settings
            else QSystemTrayIcon.MessageIcon.Information
        )
        self._tray.showMessage(title, msg, icon, 5000)

    def _on_tray_message_clicked(self) -> None:
        if self._pending_open_settings_on_click:
            self._pending_open_settings_on_click = False
            self.open_settings()

    def _apply_hotkeys_and_refresh_menu(self, notify_conflicts: bool = False) -> None:
        statuses = self._hotkeys.apply_bindings(self._cfg.hotkeys)
        self._rebuild_tray_menu()

        conflicts = self._hotkeys.get_conflicts()
        if notify_conflicts:
            if conflicts:
                lines = [
                    f"{HOTKEY_LABELS.get(c.action, c.action)}（{c.combo}）：{c.message}"
                    for c in conflicts
                ]
                self._notify(
                    "SnapRead 快捷键冲突提醒",
                    "以下快捷键被其他软件占用，点此通知可立刻修改：\n" + "\n".join(lines),
                    open_settings=True,
                )
            else:
                shot_hk = self._cfg.hotkeys.get("screenshot") or "未设置"
                tts_hk = self._cfg.hotkeys.get("selection_tts") or "未设置"
                tr_hk = self._cfg.hotkeys.get("selection_translate") or "未设置"
                self._notify(
                    "SnapRead 已在托盘就绪",
                    f"截图/原位翻译：{shot_hk} | 划词翻译：{tr_hk} | 划词直读：{tts_hk}",
                    open_settings=False,
                )

    def _fmt_hk(self, action: str) -> str:
        st = self._hotkeys.statuses.get(action)
        if not st or not st.combo:
            return ""
        if st.state == "ok":
            return f"  ({st.combo})"
        return f"  (⚠ {st.combo} 冲突)"

    def _rebuild_tray_menu(self) -> None:
        menu = QMenu()

        act_shot = QAction(f"✂ 截图 / 录屏 / 原位翻译{self._fmt_hk('screenshot')}", menu)
        act_shot.triggered.connect(self.start_screenshot)
        menu.addAction(act_shot)

        if self._recorder is not None:
            act_stop_rec = QAction("⏹ 停止当前录屏并保存", menu)
            act_stop_rec.triggered.connect(self._recorder.stop_and_save)
            menu.addAction(act_stop_rec)

        act_main = QAction(f"📝 打开翻译小窗{self._fmt_hk('main_window')}", menu)
        act_main.triggered.connect(self.toggle_main_window)
        menu.addAction(act_main)

        act_stop_tts = QAction(f"⏹ 停止当前朗读{self._fmt_hk('stop_tts')}", menu)
        act_stop_tts.triggered.connect(self._tts.stop)
        menu.addAction(act_stop_tts)

        menu.addSeparator()

        conflicts = self._hotkeys.get_conflicts()
        settings_title = (
            f"⚙ 设置与快捷键（⚠ {len(conflicts)} 项冲突）"
            if conflicts
            else "⚙ 设置与快捷键"
        )
        act_settings = QAction(settings_title, menu)
        act_settings.triggered.connect(self.open_settings)
        menu.addAction(act_settings)

        act_shot_dir = QAction("🖼 打开截图保存目录", menu)
        act_shot_dir.triggered.connect(self._open_screenshots_dir)
        menu.addAction(act_shot_dir)

        act_rec_dir = QAction("🎬 打开录屏保存目录", menu)
        act_rec_dir.triggered.connect(self._open_recordings_dir)
        menu.addAction(act_rec_dir)

        act_folder = QAction("📁 打开 SnapRead 文件夹", menu)
        act_folder.triggered.connect(lambda: os.startfile(str(APP_ROOT)))
        menu.addAction(act_folder)

        menu.addSeparator()

        act_restart = QAction("🔄 重启 SnapRead", menu)
        act_restart.triggered.connect(self.restart_app)
        menu.addAction(act_restart)

        act_quit = QAction("退出 SnapRead", menu)
        act_quit.triggered.connect(self.quit_app)
        menu.addAction(act_quit)

        self._tray.setContextMenu(menu)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.toggle_main_window()

    def _on_hotkey(self, action: str) -> None:
        logger.debug("触发快捷键动作: %s", action)
        if action == "screenshot":
            self.start_screenshot()
        elif action == "selection_translate":
            self.translate_selection()
        elif action == "selection_tts":
            self.speak_selection()
        elif action == "main_window":
            self.toggle_main_window()
        elif action == "stop_tts":
            self._tts.stop()

    def start_screenshot(self) -> None:
        if self._recorder is not None:
            self._recorder.raise_()
            self._notify("正在录屏中", "请先停止或取消当前录屏，再开始新的截图/录屏。", open_settings=False)
            return

        if self._overlay is not None:
            try:
                self._overlay.close()
            except Exception:
                pass
            self._overlay = None

        overlay = ScreenshotOverlay(theme_id=self._cfg.theme_id)
        overlay.action_copy.connect(self._on_screenshot_copy)
        overlay.action_save.connect(self._on_screenshot_save)
        overlay.action_inplace_translate.connect(self._on_screenshot_inplace)
        overlay.action_ocr_extract.connect(self._on_screenshot_ocr_extract)
        overlay.action_ocr_speak.connect(self._on_screenshot_ocr_speak)
        overlay.action_record.connect(self._on_screenshot_record)
        overlay.cancelled.connect(self._on_overlay_closed)
        overlay.destroyed.connect(self._on_overlay_closed)
        self._overlay = overlay
        overlay.show()
        overlay.raise_()
        overlay.activateWindow()

    def _on_screenshot_record(self, global_rect: QRect, phys_rect: dict) -> None:
        # 稍等 120ms 确保暗色截图遮罩完全消失，首帧不发暗
        QTimer.singleShot(120, lambda: self._launch_recorder(global_rect, phys_rect))

    def _launch_recorder(self, global_rect: QRect, phys_rect: dict) -> None:
        session = RegionRecorderSession(
            global_rect,
            phys_rect,
            self._cfg.recorder,
            theme_id=self._cfg.theme_id,
        )
        session.finished.connect(self._on_record_finished)
        session.failed.connect(lambda err: self._notify("录屏失败", err, open_settings=False))
        self._recorder = session
        self._rebuild_tray_menu()

    def _on_record_finished(self, file_path: str, anchor: QPoint) -> None:
        self._recorder = None
        self._rebuild_tray_menu()
        if file_path:
            p = Path(file_path)
            if p.exists():
                play_sfx("record_done", self._cfg.sound_effects_enabled)
                popup = RecordDonePopup(p, anchor, theme_id=self._cfg.theme_id)
                popup.destroyed.connect(lambda _o=None, pop=popup: self._remove_record_popup(pop))
                self._record_popups.append(popup)
                popup.show()
                popup.raise_()

    def _remove_record_popup(self, pop: RecordDonePopup) -> None:
        if pop in self._record_popups:
            self._record_popups.remove(pop)

    def _open_recordings_dir(self) -> None:
        custom = (self._cfg.recorder.get("save_dir") or "").strip()
        target = Path(custom) if custom else RECORDINGS_DIR
        ensure_dirs()
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    def _on_overlay_closed(self) -> None:
        self._overlay = None

    def _get_screenshots_dir(self) -> Path:
        custom = (self._cfg.screenshot.get("save_dir") or "").strip()
        target = Path(custom) if custom else SCREENSHOTS_DIR
        ensure_dirs()
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _open_screenshots_dir(self) -> None:
        os.startfile(str(self._get_screenshots_dir()))

    def _on_screenshot_copy(self, pixmap) -> None:
        QGuiApplication.clipboard().setPixmap(pixmap)
        play_sfx("copy", self._cfg.sound_effects_enabled)
        if self._cfg.screenshot.get("also_save_on_copy", False):
            out = self._get_screenshots_dir() / f"SnapRead_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            if pixmap.save(str(out)):
                self._notify("截图已复制并保存", f"已复制剪贴板，同时保存为 {out.name}", open_settings=False)
                return
        self._notify("截图已复制", "已复制到剪贴板，可直接 Ctrl+V 粘贴。", open_settings=False)

    def _on_screenshot_save(self, pixmap) -> None:
        save_dir = self._get_screenshots_dir()
        default_path = save_dir / f"SnapRead_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        mode = (self._cfg.screenshot.get("save_mode") or "ask").lower()

        if mode == "auto":
            if pixmap.save(str(default_path)):
                play_sfx("copy", self._cfg.sound_effects_enabled)
                self._notify("截图已保存", f"已保存至：{default_path}", open_settings=False)
            else:
                self._notify("保存失败", "无法写入截图文件，请检查保存目录权限。", open_settings=False)
            return

        chosen, _ = QFileDialog.getSaveFileName(
            None,
            "保存截图",
            str(default_path),
            "PNG 图片 (*.png);;JPEG 图片 (*.jpg *.jpeg)",
        )
        if chosen:
            if pixmap.save(chosen):
                play_sfx("copy", self._cfg.sound_effects_enabled)
                self._notify("截图已保存", f"已保存至：{chosen}", open_settings=False)
            else:
                self._notify("保存失败", "无法写入截图文件，请检查保存目录权限。", open_settings=False)

    def _on_screenshot_inplace(self, pil_img: Image.Image, global_rect: QRect, dpr: float) -> None:
        viewer = InPlaceViewer(
            image=pil_img,
            screen_rect=global_rect,
            dpr=dpr,
            ocr_engine=self._ocr,
            translator=self._translator,
            tts_engine=self._tts,
            cfg=self._cfg,
        )
        viewer.closed_signal.connect(self._remove_viewer)
        self._inplace_viewers.append(viewer)
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()

    def _remove_viewer(self, viewer) -> None:
        if viewer in self._inplace_viewers:
            self._inplace_viewers.remove(viewer)

    def _on_screenshot_ocr_extract(self, pil_img: Image.Image, global_rect: QRect) -> None:
        self._ocr_popup.show_for_image(pil_img, global_rect)

    def _on_ocr_background_copied(self, text: str) -> None:
        preview = text.replace("\n", " ").strip()
        if len(preview) > 50:
            preview = preview[:50] + "…"
        self._notify("文字已提取并复制", preview or "已复制到剪贴板，可直接 Ctrl+V 粘贴。", open_settings=False)

    def _on_screenshot_ocr_speak(self, pil_img: Image.Image) -> None:
        if self._ocr_speak_worker is not None and self._ocr_speak_worker.isRunning():
            self._ocr_speak_worker.quit()
            self._ocr_speak_worker.wait(200)

        merge = bool(self._cfg.ocr.get("merge_paragraphs", True))
        worker = _OcrSpeakWorker(pil_img, self._ocr, merge=merge)
        worker.done.connect(lambda text: self._tts.speak(text, self._cfg.tts))
        worker.failed.connect(lambda err: self._notify("截图朗读", err, open_settings=False))
        self._ocr_speak_worker = worker
        worker.start()

    def translate_selection(self) -> None:
        text = capture_selected_text()
        if not text:
            self._notify(
                "划词翻译",
                "未获取到选中文字，请先用鼠标划选文本后再按快捷键。",
                open_settings=False,
            )
            return
        self._bubble.show_for_text(text)

    def speak_selection(self) -> None:
        """划词直接朗读（不弹任何窗口）：
        - 正在朗读时：若未划新词或仍选中同一段，则停止朗读；若划了新词，则切换朗读新词；
        - 未在朗读时：有选中文字则朗读并记住；无选中文字但有上次朗读记录，则直接重复朗读上次内容。
        """
        was_speaking = self._tts.is_speaking
        text = capture_selected_text()
        if not text:
            if was_speaking:
                self._tts.stop()
            elif self._last_spoken_selection:
                self._tts.speak(self._last_spoken_selection, self._cfg.tts)
            else:
                self._notify(
                    "划词朗读",
                    "未获取到选中文字，请先用鼠标划选文本后再按快捷键。",
                    open_settings=False,
                )
            return

        if was_speaking and text == self._last_spoken_selection:
            self._tts.stop()
            return

        self._last_spoken_selection = text
        self._tts.speak(text, self._cfg.tts)

    def toggle_main_window(self) -> None:
        if self._main_win.isVisible() and not self._main_win.isMinimized():
            self._main_win.hide()
        else:
            self._main_win.showNormal()
            self._main_win.raise_()
            self._main_win.activateWindow()

    def open_settings(self) -> None:
        if self._settings_dlg is not None and self._settings_dlg.isVisible():
            self._settings_dlg.raise_()
            self._settings_dlg.activateWindow()
            return

        dlg = SettingsDialog(
            cfg=self._cfg,
            hotkey_manager=self._hotkeys,
            translator=self._translator,
            tts_engine=self._tts,
        )
        dlg.settings_saved.connect(self._on_settings_saved)
        self._settings_dlg = dlg
        dlg.exec()
        self._settings_dlg = None

    def _on_settings_saved(self) -> None:
        self._apply_hotkeys_and_refresh_menu(notify_conflicts=False)
        self._main_win.apply_theme()
        self._bubble.apply_theme()
        self._ocr_popup.apply_theme()
        for viewer in list(self._inplace_viewers):
            try:
                viewer.apply_theme()
            except Exception:
                pass

    def _cleanup_resources(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._recorder is not None:
            try:
                self._recorder.cancel_recording()
            except Exception:
                pass
            self._recorder = None
        self._hotkeys.cleanup()
        self._ocr_popup.cleanup()
        self._translator.close()
        self._tts.cleanup()
        self._tray.hide()
        if self._release_mutex_cb is not None:
            try:
                self._release_mutex_cb()
            except Exception:
                pass

    def restart_app(self) -> None:
        """释放快捷键与单实例锁后，静默拉起新进程并退出当前实例。"""
        self._cleanup_resources()

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--restart", "--silent"]
        else:
            exe = Path(sys.executable)
            pythonw = exe.with_name("pythonw.exe")
            launcher = str(pythonw if pythonw.exists() else exe)
            cmd = [launcher, str(APP_ROOT / "main.py"), "--restart", "--silent"]

        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        try:
            subprocess.Popen(
                cmd,
                cwd=str(APP_ROOT),
                creationflags=flags,
                close_fds=True,
            )
            logger.info("已触发 SnapRead 重启: %s", cmd)
        except Exception:
            logger.exception("重启 SnapRead 失败")
        self._app.quit()

    def quit_app(self) -> None:
        self._cleanup_resources()
        self._app.quit()

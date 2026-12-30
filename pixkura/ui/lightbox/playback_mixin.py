"""Lightbox animated GIF, Ugoira, QtMultimedia & OpenCV video playback mixin."""
import html
import logging
import os
import re
import subprocess
import sys
from collections import OrderedDict

from PIL import Image
try:
    import cv2
except ImportError:
    cv2 = None

from PyQt6.QtCore import (
    QEvent, QObject, QPoint, QPointF, QRectF, QRunnable, QSize, Qt,
    QThreadPool, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDesktopServices, QFont, QIcon, QImage, QKeySequence,
    QMouseEvent, QMovie, QPainter, QPen, QPixmap, QShortcut, QTransform,
    QWheelEvent,
)
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
from PyQt6.QtMultimediaWidgets import QVideoWidget
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget,
    QVBoxLayout, QWidget,
)

from pixkura.core.config import (
    ALL_MEDIA_EXT, DB_FILE, EXT_GIF, EXT_IMG, EXT_VID, EXT_ZIP,
    MAX_UGOIRA_FRAME_BYTES, MAX_UGOIRA_FRAMES, MAX_UGOIRA_TOTAL_BYTES,
    load_app_config, update_app_config,
)
from pixkura.core.i18n import (
    register_language_listener, tr, unregister_language_listener,
)
from pixkura.core.utils import (
    format_size, load_media_thumbnail, make_thumbnail_rgb, safe_single_shot,
    show_in_file_manager,
)
from pixkura.data.database import (
    add_custom_file_tag, get_file_tags, is_file_favorite, remove_file_tag,
    toggle_file_favorite,
)
from pixkura.ui.lightbox.canvas import (
    VideoDisplayWidget, ZoomableImageLabel, _LightboxImagePreloader,
    _PreloadSignals, extract_pixiv_illust_id, format_time_ms,
)
from pixkura.ui.widgets.common import FlowLayout, MinimizableDialog


class LightboxPlaybackMixin:
    def setup_media_bar(self, parent_layout):
        """Constructs sleek media playback controls bar for video and animations."""
        self.media_bar = QFrame()
        self.media_bar.setProperty("class", "media-bar")
        self.media_bar.setStyleSheet("""
            QFrame.media-bar {
                background-color: #14141c;
                border: 1px solid #272733;
                border-radius: 8px;
                padding: 4px 12px;
                margin: 0px 4px 6px 4px;
            }
        """)
        media_layout = QHBoxLayout(self.media_bar)
        media_layout.setContentsMargins(6, 4, 6, 4)
        media_layout.setSpacing(10)

        self.btn_play_pause = QPushButton("⏸")
        self.btn_play_pause.setProperty("class", "action-btn")
        self.btn_play_pause.setToolTip(tr("lb.btn_play_tip"))
        self.btn_play_pause.setStyleSheet("font-size: 14px; min-width: 36px; padding: 4px 8px;")
        self.btn_play_pause.clicked.connect(self.toggle_play_pause)
        media_layout.addWidget(self.btn_play_pause)

        self.lbl_time = QLabel("00:00 / 00:00")
        self.lbl_time.setStyleSheet("font-size: 12px; font-weight: 600; color: #9ca3af; min-width: 95px; font-family: Consolas, monospace;")
        media_layout.addWidget(self.lbl_time)

        self.slider_timeline = QSlider(Qt.Orientation.Horizontal)
        self.slider_timeline.setRange(0, 100)
        self.slider_timeline.setValue(0)
        self.slider_timeline.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 6px;
                background: #272738;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: #3b82f6;
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: #ffffff;
                border: 2px solid #3b82f6;
                width: 14px;
                height: 14px;
                margin: -4px 0;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #60a5fa;
            }
        """)
        self.slider_timeline.sliderMoved.connect(self.on_timeline_slider_moved)
        self.slider_timeline.sliderReleased.connect(self.on_timeline_slider_released)
        media_layout.addWidget(self.slider_timeline, 1)

        self.btn_loop = QPushButton(tr("lb.btn_loop"))
        self.btn_loop.setProperty("class", "action-btn")
        self.btn_loop.setToolTip(tr("lb.btn_loop_tip"))
        self.btn_loop.setCheckable(True)
        self.btn_loop.setChecked(True)
        self.btn_loop.setStyleSheet("background-color: #2563eb; color: #ffffff; border-color: #3b82f6; font-size: 11px; padding: 4px 8px;")
        self.btn_loop.clicked.connect(self.toggle_loop)
        media_layout.addWidget(self.btn_loop)

        self.btn_speed = QPushButton("1.0x")
        self.btn_speed.setProperty("class", "action-btn")
        self.btn_speed.setToolTip(tr("lb.btn_speed_tip"))
        self.btn_speed.setStyleSheet("font-size: 11px; padding: 4px 8px; min-width: 44px;")
        self.btn_speed.clicked.connect(self.cycle_speed)
        media_layout.addWidget(self.btn_speed)

        self.volume_container = QWidget()
        vol_layout = QHBoxLayout(self.volume_container)
        vol_layout.setContentsMargins(0, 0, 0, 0)
        vol_layout.setSpacing(6)

        self.btn_mute = QPushButton("🔊")
        self.btn_mute.setProperty("class", "action-btn")
        self.btn_mute.setToolTip(tr("lb.btn_mute_tip"))
        self.btn_mute.setStyleSheet("font-size: 13px; min-width: 32px; padding: 4px 6px;")
        self.btn_mute.clicked.connect(self.toggle_mute)
        vol_layout.addWidget(self.btn_mute)

        self.slider_volume = QSlider(Qt.Orientation.Horizontal)
        self.slider_volume.setRange(0, 100)
        self.slider_volume.setValue(80)
        self.slider_volume.setFixedWidth(70)
        self.slider_volume.setToolTip(tr("lb.vol_tip"))
        self.slider_volume.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 4px;
                background: #272738;
                border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: #10b981;
                border-radius: 2px;
            }
            QSlider::handle:horizontal {
                background: #ffffff;
                border: 2px solid #10b981;
                width: 12px;
                height: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }
        """)
        self.slider_volume.valueChanged.connect(self.on_volume_slider_changed)
        vol_layout.addWidget(self.slider_volume)

        media_layout.addWidget(self.volume_container)

        parent_layout.addWidget(self.media_bar)
        self.media_bar.setVisible(False)

    def stop_all_playback(self):
        """Immediately stops all audio, video, movie, and timer playback."""
        if hasattr(self, 'media_player') and self.media_player:
            try:
                self.media_player.stop()
                self.media_player.setSource(QUrl())
            except Exception:
                pass
        if hasattr(self, 'current_movie') and self.current_movie:
            try:
                self.current_movie.stop()
            except Exception:
                pass
            self.current_movie = None
        if hasattr(self, 'ugoira_timer') and self.ugoira_timer:
            try:
                self.ugoira_timer.stop()
                self.ugoira_timer.deleteLater()
            except Exception:
                pass
            self.ugoira_timer = None
        self.ugoira_frames = []
        if hasattr(self, 'cv2_timer') and self.cv2_timer:
            try:
                self.cv2_timer.stop()
                self.cv2_timer.deleteLater()
            except Exception:
                pass
            self.cv2_timer = None
        if hasattr(self, 'cv2_cap') and self.cv2_cap:
            try:
                self.cv2_cap.release()
            except Exception:
                pass
            self.cv2_cap = None

    def load_ugoira_frames(self, zip_path):
        """Extracts and parses animation frames and delay metadata from Pixiv Ugoira archives with Zip Bomb protection."""
        import zipfile
        import json
        try:
            with zipfile.ZipFile(zip_path, 'r') as z:
                names = z.namelist()
                frame_delays = {}
                for meta_name in ['animation.json', 'ugoira.json']:
                    if meta_name in names:
                        try:
                            info = z.getinfo(meta_name)
                            if info.file_size <= 5 * 1024 * 1024:
                                meta = json.loads(z.read(meta_name).decode('utf-8'))
                                for item in meta.get('frames', []):
                                    if 'file' in item:
                                        frame_delays[item['file']] = item.get('delay', 100)
                        except Exception:
                            pass
                        break

                img_names = sorted([
                    f for f in names
                    if os.path.splitext(f)[1].lower() in EXT_IMG
                    and not os.path.basename(f).startswith('.')
                    and not f.startswith('__MACOSX')
                ])[:MAX_UGOIRA_FRAMES]
                if not img_names:
                    return []

                frames = []
                total_bytes = 0
                for f in img_names:
                    try:
                        zinfo = z.getinfo(f)
                        if zinfo.file_size > MAX_UGOIRA_FRAME_BYTES:
                            continue
                        total_bytes += zinfo.file_size
                        if total_bytes > MAX_UGOIRA_TOTAL_BYTES:
                            break
                    except KeyError:
                        continue
                    data = z.read(f)
                    qimg = QImage.fromData(data)
                    if not qimg.isNull():
                        pix = QPixmap.fromImage(qimg)
                        raw_delay = frame_delays.get(f, frame_delays.get(os.path.basename(f), 100))
                        try:
                            delay = int(raw_delay) if raw_delay is not None else 100
                        except (TypeError, ValueError):
                            delay = 100
                        frames.append((pix, max(15, delay)))
                return frames
        except Exception as e:
            logging.error(f"Error loading ugoira {zip_path}: {e}")
            return []

    def start_ugoira_timer(self, delay_ms):
        if not self.ugoira_frames:
            return
        if not self.ugoira_timer:
            self.ugoira_timer = QTimer(self)
            self.ugoira_timer.setSingleShot(True)
            self.ugoira_timer.timeout.connect(self.on_ugoira_tick)
        speed = self.SPEEDS[self.speed_idx]
        interval = max(10, int(delay_ms / speed))
        self.ugoira_timer.start(interval)

    def on_ugoira_tick(self):
        if not self.ugoira_frames or self.current_media_type != 'ANIMATION':
            return
        next_idx = self.ugoira_idx + 1
        if next_idx >= len(self.ugoira_frames):
            if not self.is_looping:
                self.btn_play_pause.setText("▶")
                return
            next_idx = 0
        self.ugoira_idx = next_idx
        pix, delay = self.ugoira_frames[self.ugoira_idx]
        self.img_view.update_frame_pixmap(pix)
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.blockSignals(True)
            self.slider_timeline.setValue(self.ugoira_idx)
            self.slider_timeline.blockSignals(False)
        self.lbl_time.setText(tr("lb.frame_fmt", cur=self.ugoira_idx + 1, total=len(self.ugoira_frames)))
        self.start_ugoira_timer(delay)

    def on_movie_frame_changed(self, frame_num):
        if not self.current_movie or self.current_media_type != 'ANIMATION':
            return
        pix = self.current_movie.currentPixmap()
        if pix and not pix.isNull():
            self.img_view.update_frame_pixmap(pix)
        total = self.current_movie.frameCount()
        if total > 0:
            if not self.slider_timeline.isSliderDown():
                self.slider_timeline.blockSignals(True)
                self.slider_timeline.setValue(frame_num)
                self.slider_timeline.blockSignals(False)
            self.lbl_time.setText(tr("lb.frame_fmt", cur=frame_num + 1, total=total))
            if not self.is_looping and frame_num >= total - 1:
                self.current_movie.setPaused(True)
                self.btn_play_pause.setText("▶")
        else:
            self.lbl_time.setText(tr("lb.frame_only", cur=frame_num + 1))

    def on_player_position_changed(self, pos_ms):
        if self.current_media_type != 'VIDEO':
            return
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.blockSignals(True)
            self.slider_timeline.setValue(pos_ms)
            self.slider_timeline.blockSignals(False)
        dur_ms = self.media_player.duration()
        self.lbl_time.setText(f"{format_time_ms(pos_ms)} / {format_time_ms(dur_ms)}")

    def on_player_duration_changed(self, dur_ms):
        if self.current_media_type != 'VIDEO':
            return
        if dur_ms > 0:
            self.slider_timeline.setRange(0, dur_ms)
            pos_ms = self.media_player.position()
            self.lbl_time.setText(f"{format_time_ms(pos_ms)} / {format_time_ms(dur_ms)}")
            if self.current_video_res:
                self.lbl_resolution.setText(f"{self.current_video_res} • {format_time_ms(dur_ms)}")

    def on_player_playback_state_changed(self, state):
        if self.current_media_type != 'VIDEO':
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.btn_play_pause.setText("⏸")
        else:
            self.btn_play_pause.setText("▶")

    def on_player_media_status_changed(self, status):
        if self.current_media_type != 'VIDEO':
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.is_looping:
                self.media_player.setPosition(0)
                self.media_player.play()
            else:
                self.btn_play_pause.setText("▶")

    def on_player_error(self, error, error_string):
        if self.current_media_type != 'VIDEO':
            return
        if not self.file_paths or self.current_idx >= len(self.file_paths):
            return
        path = self.file_paths[self.current_idx]
        if os.path.splitext(path)[1].lower() not in EXT_VID:
            return
        logging.warning(f"QMediaPlayer error: {error_string} ({error}), attempting OpenCV fallback...")
        self.start_cv2_video_playback(path)

    def start_cv2_video_playback(self, path):
        if not cv2:
            return
        try:
            self.stop_all_playback()
            self.cv2_cap = cv2.VideoCapture(path)
            if not self.cv2_cap.isOpened():
                try:
                    self.cv2_cap.release()
                except Exception:
                    pass
                self.cv2_cap = None
                self.display_stack.setCurrentIndex(0)
                self.img_view.setText(tr("lb.cant_video"))
                return
            fps = self.cv2_cap.get(cv2.CAP_PROP_FPS) or 30.0
            if fps <= 0 or fps > 240:
                fps = 30.0
            self.cv2_fps = fps
            self.cv2_total_frames = int(self.cv2_cap.get(cv2.CAP_PROP_FRAME_COUNT))
            self.cv2_curr_frame = 0

            self.current_media_type = 'VIDEO'
            self.display_stack.setCurrentIndex(0)
            self.media_bar.setVisible(True)
            self.volume_container.setVisible(False)

            ret, frame = self.cv2_cap.read()
            if ret:
                h, w, ch = frame.shape
                bytes_per_line = ch * w
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                qimg = QImage(rgb.data, w, h, bytes_per_line, QImage.Format.Format_RGB888)
                pix = QPixmap.fromImage(qimg.copy())
                self.img_view.set_image(pix)
                self.lbl_resolution.setText(f"{w} × {h} • {fps:.1f} fps (CV2)")

            if self.cv2_total_frames > 0:
                self.slider_timeline.setRange(0, self.cv2_total_frames - 1)
                self.slider_timeline.setValue(0)

            interval_ms = max(10, int(1000 / (self.cv2_fps * self.SPEEDS[self.speed_idx])))
            self.cv2_timer = QTimer(self)
            self.cv2_timer.timeout.connect(self.on_cv2_tick)
            self.cv2_timer.start(interval_ms)
            self.btn_play_pause.setText("⏸")
        except Exception as e:
            logging.error(f"Error in cv2 fallback: {e}")

    def on_cv2_tick(self):
        if not self.cv2_cap or not self.cv2_cap.isOpened():
            return
        ret, frame = self.cv2_cap.read()
        if not ret:
            if self.is_looping:
                self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                self.cv2_curr_frame = 0
                ret, frame = self.cv2_cap.read()
                if not ret:
                    self.cv2_timer.stop()
                    return
            else:
                self.cv2_timer.stop()
                self.btn_play_pause.setText("▶")
                return

        self.cv2_curr_frame += 1
        h, w, ch = frame.shape
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        pix = QPixmap.fromImage(qimg.copy())
        self.img_view.update_frame_pixmap(pix)
        if not self.slider_timeline.isSliderDown():
            self.slider_timeline.setValue(self.cv2_curr_frame)
        dur_sec = (self.cv2_total_frames / self.cv2_fps) if self.cv2_fps > 0 else 0
        curr_sec = (self.cv2_curr_frame / self.cv2_fps) if self.cv2_fps > 0 else 0
        self.lbl_time.setText(f"{format_time_ms(int(curr_sec * 1000))} / {format_time_ms(int(dur_sec * 1000))}")

    def on_timeline_slider_moved(self, val):
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_cap:
                dur_sec = (self.cv2_total_frames / self.cv2_fps) if self.cv2_fps > 0 else 0
                curr_sec = (val / self.cv2_fps) if self.cv2_fps > 0 else 0
                self.lbl_time.setText(f"{format_time_ms(int(curr_sec * 1000))} / {format_time_ms(int(dur_sec * 1000))}")
            else:
                dur_ms = self.media_player.duration()
                self.lbl_time.setText(f"{format_time_ms(val)} / {format_time_ms(dur_ms)}")
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                total = self.current_movie.frameCount()
                self.lbl_time.setText(tr("lb.frame_fmt", cur=val + 1, total=total) if total > 0 else tr("lb.frame_only", cur=val + 1))
            elif self.ugoira_frames:
                self.lbl_time.setText(tr("lb.frame_fmt", cur=val + 1, total=len(self.ugoira_frames)))

    def on_timeline_slider_released(self):
        val = self.slider_timeline.value()
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_cap:
                self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, val)
                self.cv2_curr_frame = val
                ret, frame = self.cv2_cap.read()
                if ret:
                    h, w, ch = frame.shape
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
                    self.img_view.update_frame_pixmap(QPixmap.fromImage(qimg.copy()))
            else:
                self.media_player.setPosition(val)
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                self.current_movie.jumpToFrame(val)
                pix = self.current_movie.currentPixmap()
                if not pix.isNull():
                    self.img_view.update_frame_pixmap(pix)
            elif self.ugoira_frames:
                self.ugoira_idx = max(0, min(val, len(self.ugoira_frames) - 1))
                self.img_view.update_frame_pixmap(self.ugoira_frames[self.ugoira_idx][0])

    def toggle_play_pause(self):
        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_timer:
                if self.cv2_timer.isActive():
                    self.cv2_timer.stop()
                    self.btn_play_pause.setText("▶")
                else:
                    if self.cv2_cap and self.cv2_total_frames > 0 and self.cv2_curr_frame >= self.cv2_total_frames - 1:
                        self.cv2_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        self.cv2_curr_frame = 0
                    interval_ms = max(10, int(1000 / (self.cv2_fps * self.SPEEDS[self.speed_idx])))
                    self.cv2_timer.start(interval_ms)
                    self.btn_play_pause.setText("⏸")
            elif self.media_player:
                if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    self.media_player.pause()
                else:
                    if self.media_player.position() >= self.media_player.duration() and self.media_player.duration() > 0:
                        self.media_player.setPosition(0)
                    self.media_player.play()
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                if self.current_movie.state() == QMovie.MovieState.Running:
                    self.current_movie.setPaused(True)
                    self.btn_play_pause.setText("▶")
                else:
                    if self.current_movie.currentFrameNumber() >= self.current_movie.frameCount() - 1 and self.current_movie.frameCount() > 1:
                        self.current_movie.jumpToFrame(0)
                    self.current_movie.setPaused(False)
                    self.btn_play_pause.setText("⏸")
            elif self.ugoira_timer:
                if self.ugoira_timer.isActive():
                    self.ugoira_timer.stop()
                    self.btn_play_pause.setText("▶")
                else:
                    if self.ugoira_frames and self.ugoira_idx >= len(self.ugoira_frames) - 1:
                        self.ugoira_idx = 0
                        self.img_view.update_frame_pixmap(self.ugoira_frames[0][0])
                        self.slider_timeline.setValue(0)
                        self.lbl_time.setText(tr("lb.frame_fmt", cur=1, total=len(self.ugoira_frames)))
                    delay = self.ugoira_frames[self.ugoira_idx][1] if self.ugoira_frames else 100
                    self.start_ugoira_timer(delay)
                    self.btn_play_pause.setText("⏸")

    def on_space_pressed(self):
        if self.current_media_type in ('VIDEO', 'ANIMATION'):
            self.toggle_play_pause()
        else:
            self.show_next_image()

    def toggle_loop(self):
        self.is_looping = not self.is_looping
        self.btn_loop.setChecked(self.is_looping)
        if self.is_looping:
            self.btn_loop.setStyleSheet("background-color: #2563eb; color: #ffffff; border-color: #3b82f6; font-size: 11px; padding: 4px 8px;")
        else:
            self.btn_loop.setStyleSheet("background-color: #1f1f2b; color: #9ca3af; border-color: #323244; font-size: 11px; padding: 4px 8px;")

        if self.current_media_type == 'VIDEO' and self.media_player:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite if self.is_looping else 1)

    def cycle_speed(self):
        self.speed_idx = (self.speed_idx + 1) % len(self.SPEEDS)
        speed = self.SPEEDS[self.speed_idx]
        self.btn_speed.setText(f"{speed}x")

        if self.current_media_type == 'VIDEO':
            if hasattr(self, 'cv2_timer') and self.cv2_timer and self.cv2_timer.isActive():
                interval_ms = max(10, int(1000 / (self.cv2_fps * speed)))
                self.cv2_timer.setInterval(interval_ms)
            elif hasattr(self, 'media_player') and self.media_player:
                self.media_player.setPlaybackRate(speed)
        elif self.current_media_type == 'ANIMATION':
            if self.current_movie:
                self.current_movie.setSpeed(int(speed * 100))
            elif self.ugoira_timer and self.ugoira_timer.isActive():
                delay = self.ugoira_frames[self.ugoira_idx][1] if self.ugoira_frames else 100
                self.ugoira_timer.setInterval(max(10, int(delay / speed)))

    def toggle_mute(self):
        if hasattr(self, 'audio_output') and self.audio_output:
            new_muted = not self.audio_output.isMuted()
            self.audio_output.setMuted(new_muted)
            self.update_volume_ui()

    def volume_up(self):
        if self.current_media_type == 'VIDEO':
            val = min(100, self.slider_volume.value() + 5)
            self.slider_volume.setValue(val)

    def volume_down(self):
        if self.current_media_type == 'VIDEO':
            val = max(0, self.slider_volume.value() - 5)
            self.slider_volume.setValue(val)

    def on_volume_slider_changed(self, val):
        if hasattr(self, 'audio_output') and self.audio_output:
            if self.audio_output.isMuted() and val > 0:
                self.audio_output.setMuted(False)
            self.audio_output.setVolume(val / 100.0)
            self.update_volume_ui()

    def update_volume_ui(self):
        if not hasattr(self, 'audio_output') or not self.audio_output:
            return
        is_muted = self.audio_output.isMuted()
        vol = int(self.audio_output.volume() * 100)
        if is_muted or vol == 0:
            self.btn_mute.setText("🔇")
            self.btn_mute.setToolTip(tr("lb.btn_unmute_tip"))
        elif vol < 50:
            self.btn_mute.setText("🔉")
            self.btn_mute.setToolTip(tr("lb.btn_only_mute_tip"))
        else:
            self.btn_mute.setText("🔊")
            self.btn_mute.setToolTip(tr("lb.btn_only_mute_tip"))

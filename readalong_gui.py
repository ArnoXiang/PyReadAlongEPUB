#!/usr/bin/env python3
"""
Read-Along EPUB Automation — PyQt6 GUI
"""

import asyncio
import json
import os
import re
import shutil
import sys
import traceback
import zipfile
from pathlib import Path
from threading import Thread
from xml.etree import ElementTree as ET

from PyQt6.QtCore import Qt, pyqtSignal, QObject
from PyQt6.QtGui import QColor, QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QLineEdit, QPushButton, QComboBox, QCheckBox,
    QFileDialog, QTextEdit, QGroupBox, QColorDialog, QProgressBar,
    QTabWidget, QFrame, QRadioButton, QButtonGroup, QStackedWidget,
)

import logging

from readalong import (
    find_oebps_dir, find_content_opf, working_dir_for,
    load_state, save_state,
    extract_text_from_xhtml, is_already_wrapped, generate_script,
    inject_audio_into_epub, inject_background_music_into_xhtml,
    wrap_words_in_xhtml, wrap_sentences_in_xhtml,
    get_words_for_xhtml, get_sentences_for_xhtml,
    narrate_with_edge, narrate_with_elevenlabs, narrate_with_openai,
    NARRATE_ENGINES, TTS_ENGINES, DEFAULT_OVERLAY_COLOR,
    align_with_whisperx, parse_audacity_labels,
    find_audio_for_xhtml, match_aligned_to_spans, group_words_into_sentences,
    update_content_opf, update_html_namespaces, add_media_overlay_css,
    media_overlay_css, get_audio_duration,
    SMIL_TEMPLATE, PAR_TEMPLATE, AUDIO_MEDIA_TYPES,
    strip_smil_files, strip_content_opf, strip_xhtml, strip_css,
    replace_cover_image, add_readaloud_to_cover,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Log signal bridge (thread-safe logging to GUI)
# ---------------------------------------------------------------------------

class LogSignal(QObject):
    message = pyqtSignal(str)


class GuiLogHandler(logging.Handler):
    def __init__(self, signal: LogSignal):
        super().__init__()
        self.signal = signal

    def emit(self, record):
        msg = self.format(record)
        self.signal.message.emit(msg)


# ---------------------------------------------------------------------------
# Color swatch widget
# ---------------------------------------------------------------------------

class ColorButton(QPushButton):
    color_changed = pyqtSignal(str)

    def __init__(self, color: str = "#ffff00", parent=None):
        super().__init__(parent)
        self._color = color
        self.setFixedSize(60, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._pick_color)
        self._update_style()

    @property
    def color(self) -> str:
        return self._color

    @color.setter
    def color(self, value: str):
        self._color = value
        self._update_style()

    def _update_style(self):
        self.setStyleSheet(
            f"background-color: {self._color}; border: 1px solid #555; "
            f"border-radius: 4px;"
        )

    def _pick_color(self):
        c = QColorDialog.getColor(QColor(self._color), self, "Choose Color")
        if c.isValid():
            self._color = c.name()
            self._update_style()
            self.color_changed.emit(self._color)


# ---------------------------------------------------------------------------
# Helper: styled action button
# ---------------------------------------------------------------------------

def action_button(text: str, color: str) -> QPushButton:
    btn = QPushButton(f"  {text}  ")
    btn.setStyleSheet(
        f"font-size: 14px; font-weight: bold; padding: 8px 24px; "
        f"background-color: {color}; color: white; border-radius: 4px;"
    )
    return btn


def centered_row(*widgets) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addStretch()
    for w in widgets:
        row.addWidget(w)
    row.addStretch()
    return row


# ---------------------------------------------------------------------------
# Edge TTS voice loader
# ---------------------------------------------------------------------------

EDGE_VOICES_CACHE: list[dict] | None = None


def load_edge_voices() -> list[dict]:
    global EDGE_VOICES_CACHE
    if EDGE_VOICES_CACHE is not None:
        return EDGE_VOICES_CACHE
    try:
        import edge_tts
        import concurrent.futures

        async def _list():
            return await edge_tts.list_voices()

        # Handle possible running event loop (e.g., inside Qt)
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor() as pool:
                voices = pool.submit(asyncio.run, _list()).result()
        except RuntimeError:
            voices = asyncio.run(_list())

        EDGE_VOICES_CACHE = voices
        return voices
    except Exception:
        return []


# ---------------------------------------------------------------------------
# OpenAI fixed voice list
# ---------------------------------------------------------------------------

OPENAI_VOICES = ["alloy", "ash", "ballad", "coral", "echo", "fable",
                  "nova", "onyx", "sage", "shimmer"]


# ---------------------------------------------------------------------------
# Main Window
# ---------------------------------------------------------------------------

class ReadAlongWindow(QMainWindow):
    pipeline_done = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Read-Along EPUB Tool")
        self.setMinimumSize(880, 750)
        self.setAcceptDrops(True)

        # State
        self._epub_path: Path | None = None
        self._epub_dir: Path | None = None
        self._narration_path: Path | None = None
        self._bgm_path: Path | None = None
        self._labels_dir: Path | None = None
        self._cover_path: Path | None = None
        self._running = False

        # Log handler
        self._log_signal = LogSignal()
        self._log_signal.message.connect(self._append_log)
        self._log_handler = GuiLogHandler(self._log_signal)
        self._log_handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(self._log_handler)
        logging.getLogger().setLevel(logging.INFO)

        self.pipeline_done.connect(self._on_pipeline_done)

        self._build_ui()

    # ------------------------------------------------------------------ #
    # Drag & drop
    # ------------------------------------------------------------------ #

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        for url in event.mimeData().urls():
            path = Path(url.toLocalFile())
            if path.suffix.lower() == ".epub":
                self._set_epub(path)
                break

    # ------------------------------------------------------------------ #
    # UI Construction
    # ------------------------------------------------------------------ #

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setSpacing(8)

        # --- EPUB Selection ---
        file_group = QGroupBox("EPUB File")
        file_layout = QHBoxLayout(file_group)

        self._file_label = QLabel("Drag & drop or browse for an .epub file")
        self._file_label.setStyleSheet("color: #888; font-style: italic;")
        file_layout.addWidget(self._file_label, 1)

        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._browse_epub)
        file_layout.addWidget(browse_btn)

        layout.addWidget(file_group)

        # --- Workflow Tabs ---
        self._tabs = QTabWidget()

        self._tabs.addTab(self._build_prepare_tab(), "1. Prepare")
        self._tabs.addTab(self._build_wrap_tab(), "2. Wrap")
        self._tabs.addTab(self._build_audio_tab(), "3. Audio")
        self._tabs.addTab(self._build_align_tab(), "4. Align")
        self._tabs.addTab(self._build_finalize_tab(), "5. Finalize")
        self._tabs.addTab(self._build_strip_tab(), "Restore")

        layout.addWidget(self._tabs)

        # --- Log Output + Progress ---
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setVisible(False)
        layout.addWidget(self._progress)

        self._log_output = QTextEdit()
        self._log_output.setReadOnly(True)
        self._log_output.setStyleSheet(
            "font-family: Menlo, 'Courier New', monospace; font-size: 12px; "
            "background: #1a1a2e; color: #eee; border: 1px solid #333;"
        )
        self._log_output.setMinimumHeight(170)
        layout.addWidget(self._log_output)

    # ===== Tab 1: Prepare =====

    def _build_prepare_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Unpack the EPUB and generate a narration script with all text\n"
            "to be recorded. The script can be sent to a studio or used\n"
            "by the TTS engine in the next steps."
        ), row, 0, 1, 4)
        row += 1

        # Exclude
        g.addWidget(QLabel("Exclude files:"), row, 0)
        self._prepare_exclude_edit = QLineEdit()
        self._prepare_exclude_edit.setPlaceholderText(
            "e.g., cover.xhtml copyright.xhtml (space-separated)")
        g.addWidget(self._prepare_exclude_edit, row, 1, 1, 3)
        row += 1

        g.setRowStretch(row, 1)
        row += 1

        self._prepare_btn = action_button("Unpack && Generate Script", "#2d7d46")
        self._prepare_btn.clicked.connect(self._run_prepare)
        g.addLayout(centered_row(self._prepare_btn), row, 0, 1, 4)

        return tab

    # ===== Tab 2: Wrap =====

    def _build_wrap_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Wrap text in span tags so each word or sentence can be highlighted."
        ), row, 0, 1, 4)
        row += 1

        g.addWidget(QLabel("Highlight level:"), row, 0)
        self._level_combo = QComboBox()
        self._level_combo.addItem("Word — each word highlights individually", "word")
        self._level_combo.addItem("Sentence — each paragraph highlights as a unit", "sentence")
        g.addWidget(self._level_combo, row, 1, 1, 3)
        row += 1

        g.setRowStretch(row, 1)
        row += 1

        self._wrap_btn = action_button("Wrap Text", "#5a5a2d")
        self._wrap_btn.clicked.connect(self._run_wrap)
        g.addLayout(centered_row(self._wrap_btn), row, 0, 1, 4)

        return tab

    # ===== Tab 3: Audio =====

    def _build_audio_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Provide narration audio — either an existing recording or generate with TTS."
        ), row, 0, 1, 4)
        row += 1

        # --- Radio: existing vs TTS ---
        self._audio_existing_radio = QRadioButton("Use existing audio file")
        self._audio_tts_radio = QRadioButton("Generate with TTS")
        self._audio_tts_radio.setChecked(True)

        audio_group = QButtonGroup(tab)
        audio_group.addButton(self._audio_existing_radio)
        audio_group.addButton(self._audio_tts_radio)

        g.addWidget(self._audio_existing_radio, row, 0, 1, 2)
        g.addWidget(self._audio_tts_radio, row, 2, 1, 2)
        row += 1

        # --- Stacked widget: existing file vs TTS options ---
        self._audio_stack = QStackedWidget()

        # Page 0: Existing audio
        existing_page = QWidget()
        ep_layout = QGridLayout(existing_page)
        ep_layout.setContentsMargins(0, 8, 0, 0)

        ep_layout.addWidget(QLabel("Narration file:"), 0, 0)
        self._narration_label = QLabel("(none)")
        self._narration_label.setStyleSheet("color: #888;")
        ep_layout.addWidget(self._narration_label, 0, 1, 1, 2)
        narr_btn = QPushButton("Browse...")
        narr_btn.clicked.connect(self._browse_narration)
        ep_layout.addWidget(narr_btn, 0, 3)

        ep_layout.addWidget(QLabel("Background music:"), 1, 0)
        self._bgm_label = QLabel("(none, optional)")
        self._bgm_label.setStyleSheet("color: #888;")
        ep_layout.addWidget(self._bgm_label, 1, 1, 1, 2)
        bgm_btn = QPushButton("Browse...")
        bgm_btn.clicked.connect(self._browse_bgm)
        ep_layout.addWidget(bgm_btn, 1, 3)

        ep_layout.setRowStretch(2, 1)
        self._audio_stack.addWidget(existing_page)

        # Page 1: TTS options
        tts_page = QWidget()
        tp_layout = QGridLayout(tts_page)
        tp_layout.setContentsMargins(0, 8, 0, 0)

        tp_layout.addWidget(QLabel("TTS engine:"), 0, 0)
        self._engine_combo = QComboBox()
        self._engine_combo.addItem("Edge TTS (free, no API key)", "edge")
        self._engine_combo.addItem("ElevenLabs (premium quality)", "elevenlabs")
        self._engine_combo.addItem("OpenAI TTS (high quality)", "openai")
        self._engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        tp_layout.addWidget(self._engine_combo, 0, 1, 1, 3)

        # API key (hidden for Edge)
        self._api_key_label = QLabel("API key:")
        tp_layout.addWidget(self._api_key_label, 1, 0)
        self._api_key_edit = QLineEdit()
        self._api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_edit.setPlaceholderText("Paste your API key here")
        tp_layout.addWidget(self._api_key_edit, 1, 1, 1, 3)
        self._api_key_label.setVisible(False)
        self._api_key_edit.setVisible(False)

        # Voice
        tp_layout.addWidget(QLabel("Voice:"), 2, 0)
        self._voice_combo = QComboBox()
        self._voice_combo.setMinimumWidth(350)
        tp_layout.addWidget(self._voice_combo, 2, 1, 1, 2)
        self._load_voices_btn = QPushButton("Load Voices")
        self._load_voices_btn.clicked.connect(self._load_voices)
        tp_layout.addWidget(self._load_voices_btn, 2, 3)

        # Per-page
        self._per_page_check = QCheckBox(
            "Generate one audio file per page (default: single file for whole book)")
        tp_layout.addWidget(self._per_page_check, 3, 0, 1, 4)

        # Background music for TTS mode
        tp_layout.addWidget(QLabel("Background music:"), 4, 0)
        self._bgm_tts_label = QLabel("(none, optional)")
        self._bgm_tts_label.setStyleSheet("color: #888;")
        tp_layout.addWidget(self._bgm_tts_label, 4, 1, 1, 2)
        bgm_tts_btn = QPushButton("Browse...")
        bgm_tts_btn.clicked.connect(self._browse_bgm_tts)
        tp_layout.addWidget(bgm_tts_btn, 4, 3)

        tp_layout.setRowStretch(5, 1)
        self._audio_stack.addWidget(tts_page)

        g.addWidget(self._audio_stack, row, 0, 1, 4)
        row += 1

        # Toggle between pages
        self._audio_existing_radio.toggled.connect(
            lambda checked: self._audio_stack.setCurrentIndex(0 if checked else 1))
        self._audio_stack.setCurrentIndex(1)  # default to TTS

        g.setRowStretch(row, 1)
        row += 1

        self._audio_btn = action_button("Add Audio", "#7d5a2d")
        self._audio_btn.clicked.connect(self._run_audio)
        g.addLayout(centered_row(self._audio_btn), row, 0, 1, 4)

        # Populate Edge voices on startup
        self._populate_edge_voices()

        return tab

    # ===== Tab 4: Align =====

    def _build_align_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Step A: Run WhisperX to auto-generate word timestamps and export\n"
            "          Audacity labels for QA. Review/fix the labels in Audacity.\n"
            "Step B: Import the corrected labels and generate SMIL files."
        ), row, 0, 1, 4)
        row += 1

        # Audio map
        g.addWidget(QLabel("Audio map (JSON):"), row, 0)
        self._audiomap_label = QLabel("(auto-generated by Prepare)")
        self._audiomap_label.setStyleSheet("color: #888;")
        g.addWidget(self._audiomap_label, row, 1, 1, 2)
        audiomap_btn = QPushButton("Browse...")
        audiomap_btn.clicked.connect(self._browse_audio_map)
        g.addWidget(audiomap_btn, row, 3)
        row += 1

        # Separator
        sep1 = QFrame()
        sep1.setFrameShape(QFrame.Shape.HLine)
        sep1.setStyleSheet("color: #444;")
        g.addWidget(sep1, row, 0, 1, 4)
        row += 1

        # Step A: WhisperX
        g.addWidget(QLabel(
            "<b>Step A:</b> Auto-align with WhisperX and export Audacity labels"
        ), row, 0, 1, 4)
        row += 1

        self._whisperx_btn = action_button("Run WhisperX && Export Labels", "#2d5fa6")
        self._whisperx_btn.clicked.connect(self._run_whisperx)
        g.addLayout(centered_row(self._whisperx_btn), row, 0, 1, 4)
        row += 1

        # Separator
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet("color: #444;")
        g.addWidget(sep2, row, 0, 1, 4)
        row += 1

        # Step B: Import Audacity labels
        g.addWidget(QLabel(
            "<b>Step B:</b> Import QA'd Audacity labels and generate SMIL files"
        ), row, 0, 1, 4)
        row += 1

        g.addWidget(QLabel("Labels directory:"), row, 0)
        self._labels_dir_label = QLabel("(none)")
        self._labels_dir_label.setStyleSheet("color: #888;")
        g.addWidget(self._labels_dir_label, row, 1, 1, 2)
        labels_btn = QPushButton("Browse...")
        labels_btn.clicked.connect(self._browse_labels_dir)
        g.addWidget(labels_btn, row, 3)
        row += 1

        self._import_labels_btn = action_button("Import Labels && Generate SMIL", "#5a2d7d")
        self._import_labels_btn.clicked.connect(self._run_import_labels)
        g.addLayout(centered_row(self._import_labels_btn), row, 0, 1, 4)
        row += 1

        g.setRowStretch(row, 1)
        return tab

    # ===== Tab 5: Finalize =====

    def _build_finalize_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Update the OPF, HTML namespaces, and CSS, then pack into an EPUB."
        ), row, 0, 1, 4)
        row += 1

        # Overlay color
        g.addWidget(QLabel("Highlight color:"), row, 0)
        self._overlay_btn = ColorButton(DEFAULT_OVERLAY_COLOR)
        g.addWidget(self._overlay_btn, row, 1)

        self._overlay_preview = QLabel()
        self._overlay_preview.setStyleSheet("padding: 4px 12px;")
        self._update_overlay_preview()
        self._overlay_btn.color_changed.connect(lambda _: self._update_overlay_preview())
        g.addWidget(self._overlay_preview, row, 2, 1, 2)
        row += 1

        # Replacement cover image
        g.addWidget(QLabel("Cover image:"), row, 0)
        self._cover_label = QLabel("(keep original)")
        self._cover_label.setStyleSheet("color: #888;")
        g.addWidget(self._cover_label, row, 1, 1, 2)
        cover_btn = QPushButton("Browse...")
        cover_btn.clicked.connect(self._browse_cover)
        g.addWidget(cover_btn, row, 3)
        row += 1

        cover_hint = QLabel(
            "Optional: replaces the cover image. Often used to add a play button "
            "indicator. The cover is automatically made tappable to start read-along."
        )
        cover_hint.setStyleSheet("color: #888; font-style: italic; font-size: 11px;")
        cover_hint.setWordWrap(True)
        g.addWidget(cover_hint, row, 1, 1, 3)
        row += 1

        # Output filename
        g.addWidget(QLabel("Output EPUB:"), row, 0)
        self._output_edit = QLineEdit()
        self._output_edit.setPlaceholderText("(auto: <name>_readalong.epub)")
        g.addWidget(self._output_edit, row, 1, 1, 3)
        row += 1

        g.setRowStretch(row, 1)
        row += 1

        self._finalize_btn = action_button("Finalize && Pack EPUB", "#7d2d7d")
        self._finalize_btn.clicked.connect(self._run_finalize)
        g.addLayout(centered_row(self._finalize_btn), row, 0, 1, 4)
        row += 1

        # Separator + full pipeline button
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #444;")
        g.addWidget(sep, row, 0, 1, 4)
        row += 1

        self._auto_btn = action_button("Run Full Pipeline", "#2d7d46")
        self._auto_btn.setToolTip(
            "Run all steps: Prepare, Wrap, Audio (TTS), Align (WhisperX), Finalize, Pack")
        self._auto_btn.clicked.connect(self._run_auto)
        g.addLayout(centered_row(self._auto_btn), row, 0, 1, 4)

        return tab

    # ===== Strip Tab =====

    def _build_strip_tab(self) -> QWidget:
        tab = QWidget()
        g = QGridLayout(tab)
        row = 0

        g.addWidget(QLabel(
            "Remove all read-along functionality from an EPUB to prepare\n"
            "it for translation. This undoes word/sentence wrapping, deletes\n"
            "SMIL files, and removes media overlay metadata from the OPF,\n"
            "HTML, and CSS."
        ), row, 0, 1, 4)
        row += 1

        # Strip target — can be the loaded EPUB or a different one
        g.addWidget(QLabel("EPUB to strip:"), row, 0)
        self._strip_label = QLabel("(uses the loaded EPUB above)")
        self._strip_label.setStyleSheet("color: #888;")
        g.addWidget(self._strip_label, row, 1, 1, 2)
        strip_browse = QPushButton("Browse other...")
        strip_browse.clicked.connect(self._browse_strip_epub)
        g.addWidget(strip_browse, row, 3)
        row += 1

        self._strip_remove_audio = QCheckBox("Also remove audio files from the EPUB")
        g.addWidget(self._strip_remove_audio, row, 0, 1, 4)
        row += 1

        g.setRowStretch(row, 1)
        row += 1

        self._strip_btn = action_button("Remove Read-Along", "#a62d2d")
        self._strip_btn.clicked.connect(self._run_strip)
        g.addLayout(centered_row(self._strip_btn), row, 0, 1, 4)

        return tab

    def _browse_strip_epub(self):
        path = QFileDialog.getExistingDirectory(self, "Select Unpacked EPUB Directory")
        if path:
            self._strip_dir = Path(path)
            self._strip_label.setText(Path(path).name)
            self._strip_label.setStyleSheet("color: #fff;")

    def _run_strip(self):
        # Use explicitly chosen dir, or the currently loaded epub_dir
        strip_dir = getattr(self, "_strip_dir", None) or self._epub_dir
        if not strip_dir:
            self._append_log("Load an EPUB first, or browse for an unpacked EPUB directory.")
            return
        self._run_step(self._do_strip)

    # ------------------------------------------------------------------ #
    # File browse helpers
    # ------------------------------------------------------------------ #

    def _browse_epub(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select EPUB", "", "EPUB files (*.epub)")
        if path:
            self._set_epub(Path(path))

    def _set_epub(self, path: Path):
        self._epub_path = path
        self._epub_dir = None
        self._file_label.setText(path.name)
        self._file_label.setStyleSheet("color: #fff; font-style: normal; font-weight: bold;")
        self._file_label.setToolTip(str(path))

        # If the EPUB was previously prepared, restore state into the GUI
        epub_dir = path.with_suffix("")
        if epub_dir.is_dir():
            self._epub_dir = epub_dir
            state = load_state(epub_dir)
            if state:
                # Restore exclude list
                exclude = state.get("exclude", [])
                if exclude:
                    self._prepare_exclude_edit.setText(" ".join(exclude))

                # Restore level
                level = state.get("level", "word")
                idx = self._level_combo.findData(level)
                if idx >= 0:
                    self._level_combo.setCurrentIndex(idx)

                # Restore audio map path
                work_dir = working_dir_for(epub_dir)
                am = work_dir / "audio_map.json"
                if am.exists():
                    self._audiomap_label.setText("audio_map.json")
                    self._audiomap_label.setToolTip(str(am))
                    self._audiomap_label.setStyleSheet("color: #fff;")

                # Restore labels dir
                labels_dir = work_dir / "audacity_labels"
                if labels_dir.is_dir():
                    self._labels_dir = labels_dir
                    self._labels_dir_label.setText(labels_dir.name)
                    self._labels_dir_label.setStyleSheet("color: #fff;")

                self._append_log(f"Restored previous session for {epub_dir.name}/")

    def _browse_narration(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Narration Audio", "",
            "Audio files (*.mp3 *.m4a *.wav *.ogg *.aac *.flac *.mp4)")
        if path:
            self._narration_path = Path(path)
            self._narration_label.setText(Path(path).name)
            self._narration_label.setStyleSheet("color: #fff;")

    def _browse_bgm(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Background Music", "",
            "Audio files (*.mp3 *.m4a *.wav *.ogg *.aac *.flac)")
        if path:
            self._bgm_path = Path(path)
            self._bgm_label.setText(Path(path).name)
            self._bgm_label.setStyleSheet("color: #fff;")

    def _browse_bgm_tts(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Background Music", "",
            "Audio files (*.mp3 *.m4a *.wav *.ogg *.aac *.flac)")
        if path:
            self._bgm_path = Path(path)
            self._bgm_tts_label.setText(Path(path).name)
            self._bgm_tts_label.setStyleSheet("color: #fff;")

    def _browse_cover(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Replacement Cover Image", "",
            "Image files (*.jpg *.jpeg *.png *.gif *.webp)")
        if path:
            self._cover_path = Path(path)
            self._cover_label.setText(Path(path).name)
            self._cover_label.setStyleSheet("color: #fff;")

    def _browse_labels_dir(self):
        path = QFileDialog.getExistingDirectory(self, "Select Audacity Labels Directory")
        if path:
            self._labels_dir = Path(path)
            self._labels_dir_label.setText(Path(path).name)
            self._labels_dir_label.setStyleSheet("color: #fff;")

    def _browse_audio_map(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Audio Map JSON", "", "JSON files (*.json)")
        if path:
            self._audiomap_label.setText(Path(path).name)
            self._audiomap_label.setToolTip(path)
            self._audiomap_label.setStyleSheet("color: #fff;")

    # ------------------------------------------------------------------ #
    # Engine / Voice helpers
    # ------------------------------------------------------------------ #

    def _on_engine_changed(self, idx):
        engine = self._engine_combo.currentData()
        needs_key = engine in ("elevenlabs", "openai")
        self._api_key_label.setVisible(needs_key)
        self._api_key_edit.setVisible(needs_key)
        if engine == "elevenlabs":
            self._api_key_edit.setPlaceholderText("Paste your ElevenLabs API key")
        elif engine == "openai":
            self._api_key_edit.setPlaceholderText("Paste your OpenAI API key")
        # Reset voice combo
        self._voice_combo.clear()
        if engine == "edge":
            self._populate_edge_voices()
            self._load_voices_btn.setVisible(False)
        elif engine == "openai":
            for v in OPENAI_VOICES:
                self._voice_combo.addItem(v, v)
            self._load_voices_btn.setVisible(False)
        else:
            self._voice_combo.addItem("(click Load Voices after entering API key)", "")
            self._load_voices_btn.setVisible(True)

    def _populate_edge_voices(self):
        """Populate the voice combo with Edge TTS voices."""
        self._voice_combo.clear()
        voices = load_edge_voices()
        if not voices:
            self._voice_combo.addItem("en-US-AndrewMultilingualNeural (default)", "")
            return
        # Group by locale, English first
        en_voices = [v for v in voices if v["Locale"].startswith("en-")]
        other_voices = [v for v in voices if not v["Locale"].startswith("en-")]

        self._voice_combo.addItem("-- English voices --", "")
        for v in sorted(en_voices, key=lambda x: x["ShortName"]):
            label = f"{v['ShortName']}  ({v['Gender']}, {v['Locale']})"
            self._voice_combo.addItem(label, v["ShortName"])

        self._voice_combo.addItem("-- Other languages --", "")
        for v in sorted(other_voices, key=lambda x: (x["Locale"], x["ShortName"])):
            label = f"{v['ShortName']}  ({v['Gender']}, {v['Locale']})"
            self._voice_combo.addItem(label, v["ShortName"])

        # Select a good default
        for i in range(self._voice_combo.count()):
            if "AndrewMultilingual" in (self._voice_combo.itemData(i) or ""):
                self._voice_combo.setCurrentIndex(i)
                break

        self._load_voices_btn.setVisible(False)

    def _load_voices(self):
        """Load voices for ElevenLabs (requires API key)."""
        engine = self._engine_combo.currentData()
        api_key = self._api_key_edit.text().strip()

        if engine == "elevenlabs":
            if not api_key:
                self._append_log("Enter your ElevenLabs API key first.")
                return
            try:
                from elevenlabs import ElevenLabs
                client = ElevenLabs(api_key=api_key)
                response = client.voices.get_all()
                self._voice_combo.clear()
                for voice in response.voices:
                    self._voice_combo.addItem(
                        f"{voice.name} ({voice.category})",
                        voice.voice_id
                    )
                self._append_log(f"Loaded {len(response.voices)} ElevenLabs voices.")
            except ImportError:
                self._append_log("Install elevenlabs: pip install elevenlabs")
            except Exception as e:
                self._append_log(f"Error loading voices: {e}")

    def _update_overlay_preview(self):
        color = self._overlay_btn.color
        self._overlay_preview.setText(
            f'<span style="background-color:{color}; color:red; padding: 2px 6px;">'
            f'  Highlighted text preview  </span>'
        )
        self._overlay_preview.setTextFormat(Qt.TextFormat.RichText)

    # ------------------------------------------------------------------ #
    # Gather settings
    # ------------------------------------------------------------------ #

    def _get_settings(self) -> dict:
        exclude_text = self._prepare_exclude_edit.text().strip()
        exclude = exclude_text.split() if exclude_text else []

        # Voice: from combo data, or from combo text if data is empty
        voice_data = self._voice_combo.currentData()
        voice = voice_data if voice_data else None

        audiomap_tooltip = self._audiomap_label.toolTip()
        file_audio_map = audiomap_tooltip if audiomap_tooltip and Path(audiomap_tooltip).exists() else None

        output_text = self._output_edit.text().strip()
        if not output_text and self._epub_path:
            output_text = str(self._epub_path.with_name(
                self._epub_path.stem + "_readalong.epub"))

        engine = self._engine_combo.currentData()
        api_key = self._api_key_edit.text().strip()

        return {
            "epub_path": self._epub_path,
            "epub_dir": self._epub_dir,
            "narration_path": self._narration_path,
            "bgm_path": self._bgm_path,
            "level": self._level_combo.currentData(),
            "exclude": exclude,
            "use_tts": self._audio_tts_radio.isChecked(),
            "engine": engine,
            "api_key": api_key,
            "voice": voice,
            "per_page": self._per_page_check.isChecked(),
            "labels_dir": self._labels_dir,
            "file_audio_map": file_audio_map,
            "overlay_color": self._overlay_btn.color,
            "cover_path": self._cover_path,
            "output": output_text,
        }

    # ------------------------------------------------------------------ #
    # Pipeline control
    # ------------------------------------------------------------------ #

    def _set_running(self, running: bool):
        self._running = running
        for btn in (self._prepare_btn, self._wrap_btn, self._audio_btn,
                    self._whisperx_btn, self._import_labels_btn,
                    self._finalize_btn, self._auto_btn, self._strip_btn):
            btn.setEnabled(not running)
        self._progress.setVisible(running)

    def _on_pipeline_done(self, message: str):
        self._set_running(False)
        if message.startswith("ERROR:"):
            self._append_log(f"\n--- ERROR ---\n{message[6:]}")
        else:
            self._append_log(f"\n--- DONE ---\n{message}")

    def _start_thread(self, target, settings=None):
        if not self._epub_path:
            self._append_log("Please select an EPUB file first.")
            return
        self._log_output.clear()
        self._set_running(True)
        Thread(target=target, args=(settings or self._get_settings(),),
               daemon=True).start()

    # ------------------------------------------------------------------ #
    # Button handlers — thin wrappers that emit pipeline_done
    # ------------------------------------------------------------------ #

    def _run_step(self, do_fn, pre_check=None):
        """Run a pipeline step in a thread, catching errors and emitting done."""
        if pre_check:
            msg = pre_check()
            if msg:
                self._append_log(msg)
                return

        def _wrapper(s):
            try:
                result = do_fn(s)
                self.pipeline_done.emit(result or "Done.")
            except Exception:
                self.pipeline_done.emit(f"ERROR:{traceback.format_exc()}")

        self._start_thread(_wrapper)

    def _run_prepare(self):
        self._run_step(self._do_prepare)

    def _run_wrap(self):
        self._run_step(self._do_wrap,
                       lambda: None if self._epub_dir else "Run Prepare first to unpack the EPUB.")

    def _run_audio(self):
        self._run_step(self._do_audio,
                       lambda: None if self._epub_dir else "Run Prepare and Wrap first.")

    def _run_whisperx(self):
        self._run_step(self._do_whisperx,
                       lambda: None if self._epub_dir else "Run Prepare, Wrap, and Audio first.")

    def _run_import_labels(self):
        def _check():
            if not self._epub_dir:
                return "Run previous steps first."
            if not self._labels_dir:
                return "Select the Audacity labels directory first."
            return None
        self._run_step(self._do_import_labels, _check)

    def _run_finalize(self):
        self._run_step(self._do_finalize,
                       lambda: None if self._epub_dir else "Run previous steps first.")

    def _run_auto(self):
        def _auto(s):
            try:
                logger.info("=" * 50)
                logger.info("Read-Along EPUB — Full Pipeline")
                logger.info("=" * 50)

                logger.info("\n--- Step 1: Prepare ---")
                self._do_prepare(s)

                logger.info("\n--- Step 2: Wrap ---")
                self._do_wrap(s)

                logger.info("\n--- Step 3: Audio ---")
                self._do_audio(s)

                logger.info("\n--- Step 4: WhisperX Align ---")
                self._do_whisperx(s)

                logger.info("\n--- Step 5: Generate SMIL ---")
                self._labels_dir = working_dir_for(self._epub_dir) / "audacity_labels"
                self._do_import_labels(s)

                logger.info("\n--- Step 6: Finalize + Pack ---")
                self._do_finalize(s)

                output = Path(s["output"])
                self.pipeline_done.emit(f"Pipeline complete!\nOutput: {output.name}")
            except Exception:
                self.pipeline_done.emit(f"ERROR:{traceback.format_exc()}")

        self._start_thread(_auto)


    # ------------------------------------------------------------------ #
    # Pipeline steps — return success message, raise on error.
    # Called by _run_step() for individual buttons, or by _run_auto().
    # ------------------------------------------------------------------ #

    def _do_prepare(self, s: dict) -> str:
        epub_path = s["epub_path"]
        out_dir = epub_path.with_suffix("")
        exclude = set(s["exclude"])

        if not out_dir.exists():
            logger.info(f"Unpacking {epub_path.name}...")
            with zipfile.ZipFile(epub_path, "r") as zf:
                zf.extractall(out_dir)
        else:
            logger.info(f"Using existing directory: {out_dir.name}/")

        oebps = find_oebps_dir(out_dir)
        opf_path = find_content_opf(out_dir)
        logger.info(f"Content directory: {oebps.relative_to(out_dir)}")

        tree = ET.parse(opf_path)
        root = tree.getroot()
        ns = {"opf": "http://www.idpf.org/2007/opf"}
        manifest = root.find(".//opf:manifest", ns)
        if manifest is None:
            manifest = root.find(".//{http://www.idpf.org/2007/opf}manifest")

        xhtml_files, audio_files = [], []
        if manifest is not None:
            for item in manifest:
                mt = item.get("media-type", "")
                href = item.get("href", "")
                if "xhtml" in mt or "html" in mt:
                    xhtml_files.append(href)
                if "audio" in mt:
                    audio_files.append(href)

        logger.info(f"\nXHTML files ({len(xhtml_files)}):")
        for f in xhtml_files:
            fp = oebps / f
            words = extract_text_from_xhtml(fp) if fp.exists() else []
            status = " [excluded]" if Path(f).name in exclude else ""
            logger.info(f"  {f} ({len(words)} words){status}")

        if audio_files:
            logger.info(f"\nAudio files ({len(audio_files)}):")
            for f in audio_files:
                logger.info(f"  {f}")

        work_dir = working_dir_for(out_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        book_name = out_dir.name

        page_count = generate_script(oebps, xhtml_files, book_name, work_dir, exclude)
        logger.info(f"\nGenerated narration scripts in {work_dir.name}/:")
        logger.info(f"  {book_name}_script.html  (formatted for dubbing talent)")
        logger.info(f"  {book_name}_script.txt   (plain text for TTS)")
        logger.info(f"  ({page_count} pages)")

        audio_map_path = work_dir / "audio_map.json"
        if not audio_map_path.exists():
            audio_map = {}
            for f in xhtml_files:
                xn = Path(f).name
                xs = Path(f).stem
                matched = ""
                for ar in audio_files:
                    if Path(ar).stem.lower() == xs.lower():
                        matched = ar
                        break
                audio_map[xn] = matched
            audio_map_path.write_text(json.dumps(audio_map, indent=2) + "\n")
            logger.info("Generated audio_map.json")

        state = load_state(out_dir)
        state["oebps_rel"] = str(oebps.relative_to(out_dir))
        state["opf_rel"] = str(opf_path.relative_to(out_dir))
        state["xhtml_files"] = xhtml_files
        state["audio_files"] = audio_files
        state["exclude"] = list(exclude)
        save_state(out_dir, state)

        self._epub_dir = out_dir
        self._audiomap_label.setText("audio_map.json")
        self._audiomap_label.setToolTip(str(audio_map_path))
        self._audiomap_label.setStyleSheet("color: #fff;")

        return (f"Prepared: {out_dir.name}/\n"
                f"Working folder: {work_dir.name}/\n"
                f"Scripts: {book_name}_script.html + .txt")

    def _do_wrap(self, s: dict) -> str:
        epub_dir = self._epub_dir
        state = load_state(epub_dir)
        oebps = epub_dir / state.get("oebps_rel", "OEBPS")
        level = s["level"]
        exclude = set(state.get("exclude", []))

        unit = "sentences" if level == "sentence" else "words"
        logger.info(f"Wrapping {unit}...")

        word_map = {}
        for xr in state.get("xhtml_files", []):
            xn = Path(xr).name
            if xn in exclude:
                logger.info(f"  {xn}: excluded")
                continue
            xp = oebps / xr
            if not xp.exists():
                continue
            if level == "sentence":
                count = wrap_sentences_in_xhtml(xp)
            else:
                count = wrap_words_in_xhtml(xp)
            word_map[xr] = count

        state["word_map"] = word_map
        state["level"] = level
        save_state(epub_dir, state)

        total = sum(word_map.values())
        return f"Wrapped {total} {unit} across {len(word_map)} files"

    def _do_audio(self, s: dict) -> str:
        epub_dir = self._epub_dir
        state = load_state(epub_dir)
        oebps = epub_dir / state.get("oebps_rel", "OEBPS")
        opf_path = epub_dir / state.get("opf_rel", "OEBPS/content.opf")
        word_map = state.get("word_map", {})
        exclude = set(state.get("exclude", []))

        if s["use_tts"]:
            engine_name = s["engine"]
            voice = s["voice"]

            if s["api_key"]:
                if engine_name == "elevenlabs":
                    os.environ["ELEVENLABS_API_KEY"] = s["api_key"]
                elif engine_name == "openai":
                    os.environ["OPENAI_API_KEY"] = s["api_key"]

            engine_fn = NARRATE_ENGINES.get(engine_name)
            if not engine_fn:
                raise RuntimeError(f"Unknown engine: {engine_name}")

            page_texts = {}
            for xr in word_map:
                if word_map[xr] == 0:
                    continue
                if Path(xr).name in exclude:
                    continue
                words = get_words_for_xhtml(oebps / xr)
                page_texts[xr] = " ".join(words)

            if not page_texts:
                raise RuntimeError("No text found. Run Wrap first.")

            total_chars = sum(len(t) for t in page_texts.values())
            logger.info(f"Generating narration with {engine_name}...")
            logger.info(f"  {total_chars} characters, {len(page_texts)} pages")

            audio_dir = oebps / "audio"
            audio_dir.mkdir(exist_ok=True)
            kwargs = {}
            if voice:
                kwargs["voice"] = voice

            if s["per_page"]:
                for xr, text in page_texts.items():
                    xs = Path(xr).stem
                    ap = audio_dir / f"{xs}.mp3"
                    if ap.exists():
                        logger.info(f"  {ap.name}: exists, skipping")
                        continue
                    logger.info(f"  {Path(xr).name} -> {ap.name}...")
                    try:
                        success = engine_fn(text, ap, **kwargs)
                    except Exception as tts_err:
                        raise RuntimeError(f"Failed to generate {ap.name}: {tts_err}") from tts_err
                    if not success:
                        raise RuntimeError(f"Failed to generate {ap.name} — check edge-tts install and internet.")
                    logger.info(f"    Generated ({ap.stat().st_size:,} bytes)")
                    inject_audio_into_epub(ap, oebps, opf_path,
                                           item_id=f"{xs}_narration", role="narration")
            else:
                full_text = "\n\n".join(page_texts.values())
                ap = audio_dir / "narration.mp3"
                if not ap.exists():
                    logger.info(f"  Generating narration.mp3 ({len(full_text)} chars)...")
                    try:
                        success = engine_fn(full_text, ap, **kwargs)
                    except Exception as tts_err:
                        raise RuntimeError(f"TTS generation failed: {tts_err}") from tts_err
                    if not success:
                        raise RuntimeError(
                            "TTS generation returned no audio. Check that edge-tts "
                            "is installed (pip install edge-tts) and you have internet access.")
                    logger.info(f"  Generated ({ap.stat().st_size:,} bytes)")
                inject_audio_into_epub(ap, oebps, opf_path,
                                       item_id="narration", role="narration")
                state["narration_href"] = "audio/narration.mp3"
        else:
            if not s["narration_path"]:
                raise RuntimeError("Select a narration audio file.")
            logger.info(f"Injecting narration: {s['narration_path'].name}")
            href = inject_audio_into_epub(
                s["narration_path"], oebps, opf_path,
                item_id="narration", role="narration")
            state["narration_href"] = href

        if s["bgm_path"]:
            logger.info(f"Injecting background music: {s['bgm_path'].name}")
            bgm_href = inject_audio_into_epub(
                s["bgm_path"], oebps, opf_path,
                item_id="soundtrack", role="background music")
            inject_background_music_into_xhtml(oebps, state.get("xhtml_files", []), bgm_href)

        # Re-read audio files from manifest
        tree = ET.parse(opf_path)
        root = tree.getroot()
        ns = {"opf": "http://www.idpf.org/2007/opf"}
        manifest = root.find(".//opf:manifest", ns)
        if manifest is None:
            manifest = root.find(".//{http://www.idpf.org/2007/opf}manifest")
        af = [item.get("href", "") for item in (manifest or []) if "audio" in item.get("media-type", "")]
        state["audio_files"] = af

        # Update audio_map.json in working directory
        audio_map_path = working_dir_for(epub_dir) / "audio_map.json"
        narr = state.get("narration_href", "")
        audio_map = {}
        for xr in word_map:
            xn = Path(xr).name
            xs = Path(xr).stem
            matched = next((ar for ar in af if Path(ar).stem.lower() == xs.lower()), "")
            if not matched and narr:
                matched = narr
            audio_map[xn] = matched
        audio_map_path.write_text(json.dumps(audio_map, indent=2) + "\n")

        save_state(epub_dir, state)
        return "Audio added successfully!"

    def _do_whisperx(self, s: dict) -> str:
        epub_dir = self._epub_dir
        state = load_state(epub_dir)
        oebps = epub_dir / state.get("oebps_rel", "OEBPS")
        word_map = state.get("word_map", {})
        audio_files = state.get("audio_files", [])
        narration_href = state.get("narration_href")
        level = state.get("level", "word")

        manual_map = {}
        if s["file_audio_map"]:
            data = json.loads(Path(s["file_audio_map"]).read_text())
            manual_map = {k: v for k, v in data.items() if v}

        unit = "sentences" if level == "sentence" else "words"

        # Determine audio file for each page
        page_audio = {}  # xr -> audio_path
        for xr, count in word_map.items():
            if count == 0:
                continue
            xn = Path(xr).name
            audio_path = None
            if xn in manual_map:
                audio_path = oebps / manual_map[xn]
            if not audio_path or not audio_path.exists():
                audio_path = find_audio_for_xhtml(xr, oebps, audio_files, narration_href)
            if audio_path and audio_path.exists():
                page_audio[xr] = audio_path

        # Detect single-audio mode (all pages share the same audio file)
        unique_audios = set(str(a) for a in page_audio.values())
        single_audio = len(unique_audios) == 1 and len(page_audio) > 1

        if single_audio:
            # Single-audio mode: run WhisperX once, split across pages
            audio_path = list(page_audio.values())[0]
            logger.info(f"Running WhisperX alignment ({level} level, single-audio mode)...")
            logger.info(f"  Narration: {audio_path.name}")

            # Collect all words in spine order
            all_words = []
            page_boundaries = []  # (xr, start_idx, end_idx, sentences_or_none)
            for xr in page_audio:
                xp = oebps / xr
                if level == "sentence":
                    sentences = get_sentences_for_xhtml(xp)
                    words = []
                    for sent in sentences:
                        words.extend(sent.split())
                else:
                    sentences = None
                    words = get_words_for_xhtml(xp)
                start_idx = len(all_words)
                all_words.extend(words)
                page_boundaries.append((xr, start_idx, len(all_words), sentences))

            logger.info(f"  Total: {len(all_words)} words across {len(page_boundaries)} pages")
            aligned = align_with_whisperx(audio_path, all_words)

            if len(aligned) != len(all_words):
                logger.info(f"  WARNING: WhisperX found {len(aligned)} words, expected {len(all_words)}")

            # Split timestamps across pages
            timestamps = {}
            for xr, start_idx, end_idx, sentences in page_boundaries:
                page_aligned = aligned[start_idx:end_idx] if end_idx <= len(aligned) else aligned[start_idx:]
                page_count = word_map[xr]

                if level == "sentence" and sentences:
                    matched = group_words_into_sentences(page_aligned, sentences)
                else:
                    matched = match_aligned_to_spans(
                        all_words[start_idx:end_idx], page_aligned, page_count)
                timestamps[xr] = matched
                if matched:
                    logger.info(f"  {Path(xr).name}: {len(matched)} {unit} "
                                f"({matched[0]['start']:.1f}s - {matched[-1]['end']:.1f}s)")
        else:
            # Per-page mode: run WhisperX independently on each page's audio
            logger.info(f"Running WhisperX alignment ({level} level, per-page mode)...")
            timestamps = {}
            for xr in page_audio:
                count = word_map[xr]
                xp = oebps / xr
                xn = Path(xr).name
                audio_path = page_audio[xr]

                if level == "sentence":
                    sentences = get_sentences_for_xhtml(xp)
                    words = []
                    for sent in sentences:
                        words.extend(sent.split())
                else:
                    sentences = None
                    words = get_words_for_xhtml(xp)

                logger.info(f"  {xn} ({count} {unit}, {len(words)} words) <- {audio_path.name}")
                aligned = align_with_whisperx(audio_path, words)

                if level == "sentence" and sentences:
                    matched = group_words_into_sentences(aligned, sentences)
                else:
                    matched = match_aligned_to_spans(words, aligned, count)
                timestamps[xr] = matched

        state["timestamps"] = timestamps
        save_state(epub_dir, state)

        # Export Audacity labels for QA in working directory
        work_dir = working_dir_for(epub_dir)
        book_name = epub_dir.name

        # Single combined label file for easy Audacity import
        combined_lines = []
        for xr in sorted(timestamps.keys()):
            ts_list = timestamps[xr]
            xs = Path(xr).stem
            for ts in ts_list:
                # Label format: "page:word_id" so we can split back later
                combined_lines.append(
                    f"{ts['start']:.6f}\t{ts['end']:.6f}\t{xs}:{ts['word_id']}")

        combined_path = work_dir / f"{book_name}_labels.txt"
        combined_path.write_text("\n".join(combined_lines) + "\n")

        # Also keep per-page files for the import step
        labels_dir = work_dir / "audacity_labels"
        labels_dir.mkdir(exist_ok=True)
        for xr, ts_list in timestamps.items():
            xs = Path(xr).stem
            label_path = labels_dir / f"{xs}.txt"
            lines = [f"{ts['start']:.6f}\t{ts['end']:.6f}\t{ts['word_id']}" for ts in ts_list]
            label_path.write_text("\n".join(lines) + "\n")

        total = sum(len(v) for v in timestamps.values())
        logger.info(f"\nAligned {total} {unit}")
        logger.info(f"\nExported for Audacity QA:")
        logger.info(f"  {combined_path.name}  (single file — import this into Audacity)")
        logger.info(f"  {labels_dir.name}/    (per-page files)")
        logger.info(f"\nWorkflow:")
        logger.info(f"  1. Open narration audio in Audacity")
        logger.info(f"  2. File > Import > Labels > {combined_path.name}")
        logger.info(f"  3. Fix word boundaries by dragging label edges")
        logger.info(f"  4. File > Export Other > Labels")
        logger.info(f"  5. Save as {combined_path.name} (overwrite)")
        logger.info(f"  6. Click 'Import Labels & Generate SMIL' (Step B)")

        self._labels_dir = labels_dir
        self._labels_dir_label.setText(labels_dir.name)
        self._labels_dir_label.setStyleSheet("color: #fff;")

        return (f"WhisperX aligned {total} {unit}.\n"
                f"Labels: {combined_path.name}\n"
                f"Import into Audacity, fix, export, then run Step B.")

    def _do_import_labels(self, s: dict) -> str:
        epub_dir = self._epub_dir
        state = load_state(epub_dir)
        oebps = epub_dir / state.get("oebps_rel", "OEBPS")
        word_map = state.get("word_map", {})
        audio_files = state.get("audio_files", [])
        narration_href = state.get("narration_href")
        level = state.get("level", "word")
        labels_dir = self._labels_dir

        manual_map = {}
        if s["file_audio_map"]:
            data = json.loads(Path(s["file_audio_map"]).read_text())
            manual_map = {k: v for k, v in data.items() if v}

        prefix = "S" if level == "sentence" else "W"
        unit = "sentences" if level == "sentence" else "words"

        # Check for combined label file first (page:W1 format)
        work_dir = working_dir_for(epub_dir)
        book_name = epub_dir.name
        combined_path = work_dir / f"{book_name}_labels.txt"

        if combined_path.exists():
            logger.info(f"Importing combined labels from {combined_path.name}...")
            # Parse combined file and split by page
            page_labels = {}  # page_stem -> [(start, end, word_id), ...]
            for line in combined_path.read_text().strip().splitlines():
                parts = line.split("\t")
                if len(parts) >= 3 and ":" in parts[2]:
                    start = float(parts[0])
                    end = float(parts[1])
                    page_stem, word_id = parts[2].split(":", 1)
                    page_labels.setdefault(page_stem, []).append(
                        {"start": start, "end": end, "word_id": word_id})

            # Also update per-page files for consistency
            labels_dir.mkdir(exist_ok=True)
            timestamps = {}
            for xr, count in word_map.items():
                if count == 0:
                    continue
                xs = Path(xr).stem
                if xs not in page_labels:
                    logger.info(f"  {Path(xr).name}: no labels in combined file")
                    continue
                ts = page_labels[xs][:count]
                timestamps[xr] = ts
                logger.info(f"  {Path(xr).name}: {len(ts)} timestamps")

                # Write per-page file
                per_page = labels_dir / f"{xs}.txt"
                lines = [f"{t['start']:.6f}\t{t['end']:.6f}\t{t['word_id']}" for t in ts]
                per_page.write_text("\n".join(lines) + "\n")
        else:
            # Fall back to per-page label files
            logger.info("Importing per-page Audacity labels...")
            timestamps = {}
            for xr, count in word_map.items():
                if count == 0:
                    continue
                xs = Path(xr).stem
                lf = labels_dir / f"{xs}.txt"
                if not lf.exists():
                    logger.info(f"  {Path(xr).name}: no label file")
                    continue
                labels = parse_audacity_labels(lf)
                if len(labels) != count:
                    logger.info(f"  WARNING: {lf.name} has {len(labels)} labels, expected {count}")
                ts = [{"word_id": f"{prefix}{i+1}", "start": l["start"], "end": l["end"]}
                      for i, l in enumerate(labels[:count])]
                timestamps[xr] = ts
                logger.info(f"  {Path(xr).name}: {len(ts)} timestamps")

        state["timestamps"] = timestamps
        save_state(epub_dir, state)

        # Generate SMIL
        logger.info("\nGenerating SMIL files...")
        smil_map = {}
        for xr, wts in timestamps.items():
            if not wts:
                continue
            xstem = Path(xr).stem
            xname = Path(xr).name
            xdir = str(Path(xr).parent)

            audio_path = None
            if xname in manual_map:
                audio_path = oebps / manual_map[xname]
            if not audio_path or not audio_path.exists():
                audio_path = find_audio_for_xhtml(xr, oebps, audio_files, narration_href)
            if not audio_path:
                logger.info(f"  {xname}: no audio for SMIL")
                continue

            smil_fn = f"{xstem}.smil"
            smil_rel = str(Path(xdir) / smil_fn) if xdir != "." else smil_fn
            smil_path = oebps / smil_rel

            audio_abs = audio_path.resolve()
            smil_dir_abs = smil_path.parent.resolve()
            audio_ref = str(os.path.relpath(audio_abs, smil_dir_abs))

            pars = [PAR_TEMPLATE.format(
                par_id=i, xhtml_ref=xname, word_id=ts["word_id"],
                audio_ref=audio_ref,
                begin=f"{ts['start']:.6f}", end=f"{ts['end']:.6f}")
                for i, ts in enumerate(wts, 1)]

            smil_content = SMIL_TEMPLATE.format(pars="\n".join(pars))
            smil_path.parent.mkdir(parents=True, exist_ok=True)
            smil_path.write_text(smil_content.strip() + "\n", encoding="utf-8")
            smil_map[xr] = smil_rel
            logger.info(f"  {smil_rel}: {len(wts)} entries")

        state["smil_map"] = smil_map
        save_state(epub_dir, state)

        total = sum(len(v) for v in timestamps.values())
        return f"Imported {total} timestamps, generated {len(smil_map)} SMIL files."

    def _do_finalize(self, s: dict) -> str:
        epub_dir = self._epub_dir
        state = load_state(epub_dir)
        oebps = epub_dir / state.get("oebps_rel", "OEBPS")
        opf_path = epub_dir / state.get("opf_rel", "OEBPS/content.opf")
        smil_map = state.get("smil_map", {})
        audio_files = state.get("audio_files", [])
        exclude = set(state.get("exclude", []))

        if not smil_map:
            raise RuntimeError("No SMIL files. Run Align first.")

        logger.info("Finalizing EPUB...")

        update_content_opf(opf_path, oebps, smil_map, audio_files)
        logger.info("  Updated content.opf")

        for xr in state.get("xhtml_files", []):
            if Path(xr).name in exclude:
                continue
            xp = oebps / xr
            if xp.exists():
                update_html_namespaces(xp)

        add_media_overlay_css(oebps, color=s["overlay_color"])
        logger.info(f"  Overlay color: {s['overlay_color']}")

        # Replace cover image if a new one was provided
        cover_path = s.get("cover_path")
        if cover_path:
            opf_path_full = epub_dir / state.get("opf_rel", "OEBPS/content.opf")
            replace_cover_image(oebps, opf_path_full, cover_path)

        # Make the cover tappable to start read-along
        add_readaloud_to_cover(oebps, state.get("xhtml_files", []))

        output = Path(s["output"])
        if output.exists():
            shutil.move(str(output), str(output.with_suffix(".epub.bak")))

        logger.info(f"  Packing {output.name}...")
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
            mt = epub_dir / "mimetype"
            if mt.exists():
                zf.write(mt, "mimetype", compress_type=zipfile.ZIP_STORED)
            for root, dirs, files in os.walk(epub_dir):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for f in sorted(files):
                    if f.startswith(".") or f == "mimetype":
                        continue
                    fp = Path(root) / f
                    zf.write(fp, str(fp.relative_to(epub_dir)))

        size = output.stat().st_size
        return f"EPUB written: {output.name} ({size:,} bytes)"

    def _do_strip(self, s: dict) -> str:
        strip_dir = getattr(self, "_strip_dir", None) or self._epub_dir
        oebps = find_oebps_dir(strip_dir)
        opf_path = find_content_opf(strip_dir)

        logger.info(f"Stripping read-along from {strip_dir.name}...")

        deleted = strip_smil_files(oebps)
        if deleted:
            logger.info(f"  Deleted {len(deleted)} SMIL files")
        else:
            logger.info(f"  No SMIL files found")

        strip_content_opf(opf_path)
        logger.info(f"  Cleaned content.opf")

        total_words = total_sents = total_audio = total_buttons = xhtml_count = 0
        for xhtml_path in sorted(oebps.rglob("*.xhtml")):
            counts = strip_xhtml(xhtml_path)
            if any(counts.values()):
                xhtml_count += 1
                total_words += counts["words_unwrapped"]
                total_sents += counts["sentences_unwrapped"]
                total_audio += counts["audio_removed"]
                total_buttons += counts["buttons_removed"]

        logger.info(f"  Cleaned {xhtml_count} XHTML files")
        if total_words:
            logger.info(f"    Unwrapped {total_words} word spans")
        if total_sents:
            logger.info(f"    Unwrapped {total_sents} sentence spans")
        if total_audio:
            logger.info(f"    Removed {total_audio} soundtrack audio tags")
        if total_buttons:
            logger.info(f"    Removed {total_buttons} play/stop buttons")

        css_mod = strip_css(oebps)
        if css_mod:
            logger.info(f"  Cleaned {css_mod} CSS files")

        if s.get("remove_audio", False) or getattr(self, "_strip_remove_audio", None) and self._strip_remove_audio.isChecked():
            audio_dir = oebps / "audio"
            if audio_dir.exists():
                audio_files = list(audio_dir.iterdir())
                for af in audio_files:
                    af.unlink()
                    logger.info(f"  Deleted {af.name}")
                if not list(audio_dir.iterdir()):
                    audio_dir.rmdir()
                logger.info(f"  Removed {len(audio_files)} audio files")

        return f"Read-along stripped from {strip_dir.name}.\nThe EPUB is ready for translation."

    # ------------------------------------------------------------------ #
    # Log Output
    # ------------------------------------------------------------------ #

    def _append_log(self, text: str):
        if text.startswith("\r"):
            cursor = self._log_output.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            cursor.movePosition(cursor.MoveOperation.StartOfBlock, cursor.MoveMode.KeepAnchor)
            cursor.insertText(text[1:])
        else:
            self._log_output.append(text)
        sb = self._log_output.verticalScrollBar()
        sb.setValue(sb.maximum())


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    from PyQt6.QtGui import QPalette
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(30, 30, 46))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(220, 220, 220))
    palette.setColor(QPalette.ColorRole.Base, QColor(25, 25, 40))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(35, 35, 55))
    palette.setColor(QPalette.ColorRole.Text, QColor(220, 220, 220))
    palette.setColor(QPalette.ColorRole.Button, QColor(45, 45, 65))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(220, 220, 220))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(80, 80, 160))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(120, 120, 140))
    app.setPalette(palette)

    window = ReadAlongWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

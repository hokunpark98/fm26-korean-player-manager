from __future__ import annotations

import os
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import QSettings, QThread, QUrl, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QKeySequence,
    QPalette,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .paths import AppPaths, safe_project_folder
from .service import (
    FacepackSummary,
    FM_SAVE_PARSER_VERSION,
    ImportSummary,
    KoreanizedSaveSummary,
    NameCSVExportSummary,
    PlayerImportService,
)
from .storage import Database, Project


class SaveImportWorker(QThread):
    progress_changed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str, str)

    def __init__(
        self, service: PlayerImportService, project_id: int, file_path: Path, parent: QWidget
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.project_id = project_id
        self.file_path = file_path

    def run(self) -> None:
        try:
            result = self.service.import_fm_save(
                self.project_id,
                self.file_path,
                lambda percent, message: self.progress_changed.emit(percent, message),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__, traceback.format_exc())


class KoreanizeSaveWorker(QThread):
    progress_changed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str, str)

    def __init__(
        self,
        service: PlayerImportService,
        project_id: int,
        source_path: Path,
        output_path: Path,
        overwrite: bool,
        translation_csv_path: Optional[Path],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.project_id = project_id
        self.source_path = source_path
        self.output_path = output_path
        self.overwrite = overwrite
        self.translation_csv_path = translation_csv_path

    def run(self) -> None:
        try:
            result = self.service.create_koreanized_save(
                self.project_id,
                self.source_path,
                self.output_path,
                lambda percent, message: self.progress_changed.emit(percent, message),
                overwrite=self.overwrite,
                translation_csv_path=self.translation_csv_path,
            )
            self.completed.emit(result)
        except MemoryError:
            self.failed.emit(
                "메모리가 부족해 새 세이브 생성을 중단했습니다. 다른 앱을 종료한 뒤 다시 시도해 주세요.",
                traceback.format_exc(),
            )
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__, traceback.format_exc())


class NameCSVExportWorker(QThread):
    progress_changed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str, str)

    def __init__(
        self,
        service: PlayerImportService,
        project_id: int,
        source_path: Path,
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.project_id = project_id
        self.source_path = source_path

    def run(self) -> None:
        try:
            result = self.service.export_name_translation_csvs(
                self.project_id,
                self.source_path,
                lambda percent, message: self.progress_changed.emit(percent, message),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__, traceback.format_exc())


class FacepackWorker(QThread):
    progress_changed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str, str)

    def __init__(
        self,
        service: PlayerImportService,
        project_id: int,
        faces_directory: Path,
        output_directory: Path,
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.project_id = project_id
        self.faces_directory = faces_directory
        self.output_directory = output_directory

    def run(self) -> None:
        try:
            result = self.service.create_facepack(
                self.project_id,
                self.faces_directory,
                self.output_directory,
                lambda percent, message: self.progress_changed.emit(percent, message),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__, traceback.format_exc())


class StatCard(QFrame):
    def __init__(self, title: str, subtitle: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("statCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 15, 18, 15)
        title_label = QLabel(title)
        title_label.setObjectName("statTitle")
        self.value_label = QLabel("0")
        value_font = QFont(self.value_label.font())
        value_font.setPointSize(27)
        value_font.setWeight(QFont.Weight.DemiBold)
        self.value_label.setFont(value_font)
        subtitle_label = QLabel(subtitle)
        subtitle_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        layout.addWidget(title_label)
        layout.addWidget(self.value_label)
        layout.addWidget(subtitle_label)

    def set_value(self, value: int) -> None:
        self.value_label.setText(format(value, ","))


class MainWindow(QMainWindow):
    def __init__(
        self, database: Database, service: PlayerImportService, paths: AppPaths
    ) -> None:
        super().__init__()
        self.database = database
        self.service = service
        self.paths = paths
        self.settings = QSettings()
        self.worker: Optional[QThread] = None
        self._koreanization_source_path: Optional[Path] = None
        self._displayed_project_id: Optional[int] = None
        self.setWindowTitle("FM26 생성선수 관리자")
        self.setMinimumSize(860, 650)
        self.resize(1040, 760)
        self.setAcceptDrops(True)

        self._build_actions()
        self._build_menu()
        self._build_ui()
        self._refresh_projects()
        self._refresh_state()

    def _build_actions(self) -> None:
        self.save_import_action = QAction("FM26 세이브 가져오기", self)
        self.save_import_action.setShortcut(QKeySequence.StandardKey.Open)
        self.save_import_action.triggered.connect(self._choose_save_file)

        self.open_exports_action = QAction("CSV·JSON 폴더 열기", self)
        self.open_exports_action.triggered.connect(self._open_export_folder)

        self.new_project_action = QAction("새 프로젝트…", self)
        self.new_project_action.setShortcut(QKeySequence.StandardKey.New)
        self.new_project_action.triggered.connect(self._create_project)

        self.reset_project_action = QAction("현재 프로젝트 데이터 초기화…", self)
        self.reset_project_action.triggered.connect(self._reset_current_project)

        self.delete_project_action = QAction("현재 프로젝트 삭제…", self)
        self.delete_project_action.triggered.connect(self._delete_current_project)

        self.quit_action = QAction("FM26 생성선수 관리자 종료", self)
        self.quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        self.quit_action.triggered.connect(self.close)

        self.about_action = QAction("FM26 생성선수 관리자 정보", self)
        self.about_action.setMenuRole(QAction.MenuRole.AboutRole)
        self.about_action.triggered.connect(self._show_about)

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("파일")
        file_menu.addAction(self.save_import_action)
        file_menu.addSeparator()
        file_menu.addAction(self.open_exports_action)
        file_menu.addSeparator()
        file_menu.addAction(self.quit_action)
        project_menu = self.menuBar().addMenu("프로젝트")
        project_menu.addAction(self.new_project_action)
        project_menu.addSeparator()
        project_menu.addAction(self.reset_project_action)
        project_menu.addAction(self.delete_project_action)
        help_menu = self.menuBar().addMenu("도움말")
        help_menu.addAction(self.about_action)

    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(28, 24, 28, 24)
        root.setSpacing(18)

        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title = QLabel("FM26 생성선수 관리자")
        title.setObjectName("windowTitle")
        title_font = QFont(title.font())
        title_font.setPointSize(24)
        title_font.setWeight(QFont.Weight.Bold)
        title.setFont(title_font)
        subtitle = QLabel(
            "FM26 선수 이름을 한글화하고 생성선수 전용 페이스팩을 만듭니다."
        )
        subtitle.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch()

        project_box = QVBoxLayout()
        project_caption = QLabel("작업 프로젝트")
        project_caption.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        project_row = QHBoxLayout()
        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(210)
        self.project_combo.currentIndexChanged.connect(self._refresh_state)
        self.new_project_button = QPushButton("새 프로젝트…")
        self.new_project_button.clicked.connect(self._create_project)
        self.manage_project_button = QPushButton("관리…")
        project_manage_menu = QMenu(self.manage_project_button)
        project_manage_menu.addAction(self.reset_project_action)
        project_manage_menu.addAction(self.delete_project_action)
        self.manage_project_button.setMenu(project_manage_menu)
        project_row.addWidget(self.project_combo)
        project_row.addWidget(self.new_project_button)
        project_row.addWidget(self.manage_project_button)
        project_box.addWidget(project_caption)
        project_box.addLayout(project_row)
        header.addLayout(project_box)
        root.addLayout(header)

        stats = QHBoxLayout()
        stats.setSpacing(12)
        self.total_card = StatCard("전체 선수", "현재 프로젝트")
        self.generated_card = StatCard("생성선수", "현재 세이브 기준")
        self.new_card = StatCard("신규 선수", "이전 데이터와 비교")
        self.changed_card = StatCard("변경 선수", "이전 데이터와 비교")
        for card in (self.total_card, self.generated_card, self.new_card, self.changed_card):
            stats.addWidget(card, 1)
        root.addLayout(stats)

        action_frame = QFrame()
        action_frame.setObjectName("actionFrame")
        action_frame.setFrameShape(QFrame.Shape.StyledPanel)
        action_layout = QGridLayout(action_frame)
        action_layout.setContentsMargins(20, 20, 20, 20)
        action_layout.setHorizontalSpacing(12)
        action_layout.setVerticalSpacing(10)

        self.save_analysis_button = QPushButton("FM26 세이브 가져오기")
        self.save_analysis_button.setObjectName("primaryButton")
        self.save_analysis_button.setMinimumHeight(46)
        self.save_analysis_button.setDefault(True)
        self.save_analysis_button.clicked.connect(self._choose_save_file)
        self.export_names_button = QPushButton("선수 이름 CSV 내보내기")
        self.export_names_button.setMinimumHeight(40)
        self.export_names_button.setToolTip(
            "전체 선수 중 현재 이름이 한글이 아닌 선수와 적용 가능한 번역 CSV를 만듭니다."
        )
        self.export_names_button.clicked.connect(self._start_name_csv_export)
        self.apply_translation_button = QPushButton("번역 CSV 적용하기")
        self.apply_translation_button.setMinimumHeight(40)
        self.apply_translation_button.setToolTip(
            "내보낸 CSV의 한글 이름·성·호칭 열을 채운 뒤 불러옵니다."
        )
        self.apply_translation_button.clicked.connect(
            self._choose_translation_csv
        )
        self.face_button = QPushButton("페이스팩 만들기")
        self.face_button.setMinimumHeight(40)
        self.face_button.setEnabled(False)
        self.face_button.setToolTip(
            "먼저 FM26 세이브를 가져와 생성선수를 확인해 주세요."
        )
        self.face_button.clicked.connect(self._choose_facepack_output)
        self.face_help_label = QLabel(
            "얼굴 원본은 저장소 루트의 faces 또는 ~/faces에서 자동으로 찾고 "
            "수정·삭제하지 않습니다. 저장 위치는 처음에는 빈 폴더를, 다음 시즌에는 "
            "앱이 만든 기존 페이스팩 폴더를 선택하면 기존 얼굴을 잠그고 신규 얼굴만 "
            "추가합니다."
        )
        self.face_help_label.setWordWrap(True)
        self.face_help_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        action_layout.addWidget(self.save_analysis_button, 0, 0, 1, 2)
        action_layout.addWidget(self.export_names_button, 1, 0)
        action_layout.addWidget(self.apply_translation_button, 1, 1)
        action_layout.addWidget(self.face_button, 2, 0, 1, 2)
        action_layout.addWidget(self.face_help_label, 3, 0, 1, 2)
        root.addWidget(action_frame)

        recent_frame = QFrame()
        recent_frame.setObjectName("recentFrame")
        recent_frame.setFrameShape(QFrame.Shape.StyledPanel)
        recent_layout = QGridLayout(recent_frame)
        recent_layout.setContentsMargins(18, 15, 18, 15)
        recent_layout.setHorizontalSpacing(16)
        recent_layout.setVerticalSpacing(8)
        recent_layout.setColumnStretch(1, 1)
        recent_layout.addWidget(QLabel("최근 가져온 파일"), 0, 0)
        self.recent_file_label = QLabel("불러온 파일이 없습니다.")
        self.recent_file_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.recent_file_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        recent_layout.addWidget(self.recent_file_label, 0, 1)
        recent_layout.addWidget(QLabel("가져온 시각"), 1, 0)
        self.recent_time_label = QLabel("—")
        recent_layout.addWidget(self.recent_time_label, 1, 1)
        self.open_output_button = QPushButton("CSV·JSON 폴더 열기")
        self.open_output_button.clicked.connect(self._open_export_folder)
        recent_layout.addWidget(self.open_output_button, 0, 2, 2, 1)
        root.addWidget(recent_frame)

        progress_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_label = QLabel(
            "FM26 세이브를 끌어놓거나 ‘FM26 세이브 가져오기’를 누르세요."
        )
        self.progress_label.setMinimumWidth(280)
        progress_row.addWidget(self.progress_bar, 1)
        progress_row.addWidget(self.progress_label)
        root.addLayout(progress_row)

        self.message_log = QPlainTextEdit()
        self.message_log.setReadOnly(True)
        self.message_log.setMaximumBlockCount(300)
        self.message_log.setPlaceholderText("처리 결과와 오류 메시지가 여기에 표시됩니다.")
        self.message_log.setMinimumHeight(90)
        root.addWidget(self.message_log, 1)

        self.setCentralWidget(central)
        status = QStatusBar()
        status.showMessage("준비됨")
        self.setStatusBar(status)
        self.setStyleSheet(
            """
            QFrame#statCard, QFrame#actionFrame, QFrame#recentFrame {
                background: palette(base);
                border: 1px solid palette(midlight);
                border-radius: 10px;
            }
            QPushButton#primaryButton {
                background-color: #0A84FF;
                color: white;
                border: none;
                border-radius: 8px;
                font-weight: 600;
                padding: 8px 18px;
            }
            QPushButton#primaryButton:disabled { background-color: palette(mid); }
            """
        )

    def _refresh_projects(
        self,
        select_id: Optional[int] = None,
        projects: Optional[Sequence[Project]] = None,
    ) -> None:
        current_id = select_id if select_id is not None else self.project_combo.currentData()
        if projects is None:
            projects = self.database.list_projects()
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        target_index = 0
        for index, project in enumerate(projects):
            self.project_combo.addItem(project.name, project.id)
            if project.id == current_id:
                target_index = index
        if projects:
            self.project_combo.setCurrentIndex(target_index)
        self.project_combo.blockSignals(False)

    def _refresh_state(self, *_args: object) -> None:
        project_id = self.project_combo.currentData()
        project_changed = project_id != self._displayed_project_id
        self._displayed_project_id = int(project_id) if project_id is not None else None
        if project_id is None:
            self._koreanization_source_path = None
            for card in (
                self.total_card,
                self.generated_card,
                self.new_card,
                self.changed_card,
            ):
                card.set_value(0)
            self.recent_file_label.setText("불러온 파일이 없습니다.")
            self.recent_file_label.setToolTip("")
            self.recent_time_label.setText("—")
            self.export_names_button.setEnabled(False)
            self.apply_translation_button.setEnabled(False)
            self.face_button.setEnabled(False)
            self.reset_project_action.setEnabled(False)
            self.delete_project_action.setEnabled(False)
            self.manage_project_button.setEnabled(False)
            self.open_output_button.setEnabled(False)
            self.open_exports_action.setEnabled(False)
            if project_changed and self.worker is None:
                self.progress_label.setText("새 작업 프로젝트를 만들어 주세요.")
            return
        stats = self.database.stats(int(project_id))
        latest = self.database.latest_import(int(project_id))
        latest_fm = self.database.latest_successful_fm_import(int(project_id))
        self.total_card.set_value(stats.total)
        self.generated_card.set_value(stats.generated)
        self.new_card.set_value(stats.new)
        self.changed_card.set_value(stats.changed)
        current_fm_snapshot = False
        self._koreanization_source_path = None
        if latest_fm:
            file_hash = str(latest_fm.get("file_hash") or "")
            current_fm_snapshot = (
                file_hash.startswith(
                    "fm26-save-parser-v{}:".format(FM_SAVE_PARSER_VERSION)
                )
                and self.database.is_current_fm_snapshot(
                    int(project_id),
                    FM_SAVE_PARSER_VERSION,
                    file_hash,
                )
            )
            source_value = str(latest_fm.get("file_path") or "").strip()
            source_path = Path(source_value).expanduser() if source_value else None
            if source_path is not None and source_path.suffix.lower() == ".fm" and source_path.is_file():
                self._koreanization_source_path = source_path

        can_export_names = (
            self._koreanization_source_path is not None
            and current_fm_snapshot
            and stats.total > 0
            and self.worker is None
        )
        self.export_names_button.setEnabled(can_export_names)
        self.apply_translation_button.setEnabled(can_export_names)
        can_create_facepack = (
            current_fm_snapshot
            and stats.generated > 0
            and stats.generated_missing_gender == 0
            and self.worker is None
        )
        self.face_button.setEnabled(can_create_facepack)
        if not current_fm_snapshot:
            self.face_button.setToolTip(
                "FM26 세이브를 현재 파서로 다시 가져온 뒤 사용할 수 있습니다."
            )
        elif stats.generated <= 0:
            self.face_button.setToolTip(
                "이 프로젝트에서 페이스팩을 만들 생성선수를 찾지 못했습니다."
            )
        elif stats.generated_missing_gender:
            self.face_button.setToolTip(
                "성별 코드를 확인하지 못한 생성선수가 있어 원본 세이브를 다시 가져와야 합니다."
            )
        else:
            self.face_button.setToolTip(
                "빈 폴더에 새로 만들거나 기존 앱 페이스팩의 얼굴을 잠그고 신규 얼굴만 추가합니다."
            )
        project_actions_enabled = self.worker is None
        self.reset_project_action.setEnabled(project_actions_enabled)
        self.delete_project_action.setEnabled(project_actions_enabled)
        self.manage_project_button.setEnabled(project_actions_enabled)
        self.open_output_button.setEnabled(True)
        self.open_exports_action.setEnabled(True)

        if latest:
            self.recent_file_label.setText(latest.get("file_name") or "—")
            self.recent_file_label.setToolTip(latest.get("file_path") or "")
            self.recent_time_label.setText(self._display_time(latest.get("imported_at", "")))
        else:
            self.recent_file_label.setText("불러온 파일이 없습니다.")
            self.recent_file_label.setToolTip("")
            self.recent_time_label.setText("—")
        if project_changed and self.worker is None:
            if latest and latest.get("status") == "failed":
                self.progress_label.setText("최근 FM26 세이브 가져오기에 실패했습니다.")
            elif latest:
                self.progress_label.setText("FM26 세이브 데이터가 준비되었습니다.")
            else:
                self.progress_label.setText("FM26 세이브를 가져와 주세요.")

    @staticmethod
    def _display_time(value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return value or "—"

    def _create_project(self) -> None:
        name, accepted = QInputDialog.getText(
            self, "새 프로젝트", "프로젝트 이름을 입력하세요. 예: 샘플 프로젝트"
        )
        if not accepted:
            return
        try:
            project = self.database.ensure_project(name)
        except ValueError as exc:
            QMessageBox.warning(self, "프로젝트 이름 확인", str(exc))
            return
        self._refresh_projects(project.id)
        self._refresh_state()
        self._append_log("'{}' 프로젝트를 선택했습니다.".format(project.name))

    def _reset_current_project(self) -> None:
        if self.worker is not None:
            return
        project_id = self.project_combo.currentData()
        if project_id is None:
            return
        try:
            project = self.database.get_project(int(project_id))
            stats = self.database.stats(int(project_id))
        except Exception as exc:
            QMessageBox.warning(self, "프로젝트 확인", str(exc))
            return

        answer = QMessageBox.warning(
            self,
            "프로젝트 데이터 초기화",
            (
                "‘{name}’에서 가져온 선수 데이터와 가져오기 기록을 모두 지울까요?\n\n"
                "앱 내부 선수 데이터: {players:,}명\n\n"
                "원본 .fm, 만든 한글화 세이브·페이스팩, CSV·JSON 파일과 이름 한글화 사전은 "
                "삭제되지 않습니다.\n"
                "초기화한 앱 내부 데이터는 되돌릴 수 없습니다."
            ).format(name=project.name, players=stats.total),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            result = self.database.reset_project_data(int(project_id))
        except Exception as exc:
            QMessageBox.critical(self, "초기화 실패", str(exc))
            return

        self.message_log.clear()
        self.progress_bar.setValue(0)
        self.progress_label.setText("프로젝트 데이터를 초기화했습니다.")
        self.statusBar().showMessage("프로젝트 데이터 초기화 완료", 8000)
        self._append_log(
            "‘{}’의 선수 {:,}명과 가져오기 기록 {:,}건을 초기화했습니다.".format(
                project.name, result.players_removed, result.imports_removed
            )
        )
        self._append_log(
            "원본과 생성한 한글화 세이브·페이스팩, 이름 한글화 사전은 그대로 유지했습니다."
        )
        self._refresh_state()

    def _delete_current_project(self) -> None:
        if self.worker is not None:
            return
        project_id = self.project_combo.currentData()
        if project_id is None:
            return
        try:
            project = self.database.get_project(int(project_id))
            stats = self.database.stats(int(project_id))
        except Exception as exc:
            QMessageBox.warning(self, "프로젝트 확인", str(exc))
            return

        answer = QMessageBox.warning(
            self,
            "프로젝트 삭제",
            (
                "‘{name}’ 프로젝트와 앱 내부 데이터를 삭제할까요?\n\n"
                "앱 내부 선수 데이터: {players:,}명\n\n"
                "원본 .fm, 만든 한글화 세이브·페이스팩, CSV·JSON 파일과 이름 한글화 사전은 "
                "삭제되지 않습니다.\n"
                "삭제한 프로젝트는 되돌릴 수 없습니다."
            ).format(name=project.name, players=stats.total),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            result = self.database.delete_project(int(project_id))
        except Exception as exc:
            QMessageBox.critical(self, "프로젝트 삭제 실패", str(exc))
            return

        try:
            projects = self.database.list_projects()
            next_project_id = projects[0].id if projects else None
        except Exception as exc:
            self.project_combo.blockSignals(True)
            self.project_combo.clear()
            self.project_combo.blockSignals(False)
            self._refresh_state()
            self.progress_bar.setValue(0)
            self.progress_label.setText("프로젝트는 삭제했지만 목록을 새로 고치지 못했습니다.")
            self.statusBar().showMessage("앱을 다시 열어 프로젝트 목록을 새로 고쳐 주세요.")
            QMessageBox.warning(
                self,
                "프로젝트 삭제 완료",
                (
                    "‘{}’ 프로젝트는 삭제했습니다. 다만 프로젝트 목록을 새로 고치지 "
                    "못했습니다. 앱을 다시 열어 주세요.\n\n{}"
                ).format(project.name, exc),
            )
            return

        self._refresh_projects(next_project_id, projects)
        self._refresh_state()
        self.message_log.clear()
        self.progress_bar.setValue(0)
        if projects:
            deleted_message = "‘{}’ 프로젝트를 삭제했습니다.".format(project.name)
        else:
            deleted_message = (
                "‘{}’ 프로젝트를 삭제했습니다. 새 작업 프로젝트를 만들어 주세요."
            ).format(project.name)
        self.progress_label.setText(deleted_message)
        self.statusBar().showMessage("프로젝트 삭제 완료", 8000)
        self._append_log(
            "‘{}’ 프로젝트와 앱 내부 선수 {:,}명을 삭제했습니다.".format(
                project.name, result.players_removed
            )
        )
        self._append_log(
            "원본과 생성한 한글화 세이브·페이스팩, 이름 한글화 사전은 그대로 유지했습니다."
        )

    def _choose_save_file(self) -> None:
        likely_folders = (
            Path.home() / "FootballManager/Sports Interactive/Football Manager 26/games",
            Path.home()
            / "Library/Application Support/Sports Interactive/Football Manager 26/games",
        )
        default_folder = next((path for path in likely_folders if path.is_dir()), Path.home())
        last_directory = self.settings.value("lastSaveDirectory", str(default_folder))
        file_name, _ = QFileDialog.getOpenFileName(
            self,
            "FM26 세이브 선택 — 원본은 수정하지 않습니다",
            str(last_directory),
            "FM26 세이브 (*.fm)",
        )
        if file_name:
            path = Path(file_name)
            self.settings.setValue("lastSaveDirectory", str(path.parent))
            self._start_save_analysis(path)

    def _default_faces_directory(self) -> Optional[Path]:
        environment_value = os.environ.get("FM26_MANAGER_FACES_DIR", "").strip()
        executable_path = Path(sys.executable).resolve()
        candidates = [
            Path(environment_value).expanduser() if environment_value else None,
            Path(__file__).resolve().parents[2] / "faces",
            executable_path.parent / "faces",
            executable_path.parent.parent / "Resources/faces",
            executable_path.parents[4] / "faces"
            if len(executable_path.parents) > 4
            else None,
            executable_path.parents[3] / "faces"
            if len(executable_path.parents) > 3
            else None,
            Path.cwd() / "faces",
            Path.home() / "faces",
        ]
        return next(
            (path.resolve() for path in candidates if path is not None and path.is_dir()),
            None,
        )

    def _default_fm26_graphics_location(self) -> Path:
        saved_value = str(
            self.settings.value("lastFacepackGraphicsDirectory", "") or ""
        ).strip()
        candidates = [
            Path(saved_value).expanduser() if saved_value else None,
            Path.home()
            / "Library/Application Support/Sports Interactive/Football Manager 26/graphics",
            Path.home()
            / "FootballManager/Sports Interactive/Football Manager 26/graphics",
            Path.home()
            / "Documents/Sports Interactive/Football Manager 26/graphics",
        ]
        for candidate in candidates:
            if candidate is not None and candidate.is_dir():
                return candidate
        for candidate in candidates[1:]:
            if candidate is not None and candidate.parent.is_dir():
                return candidate.parent
        return Path.home() / "Documents"

    def _choose_facepack_output(self) -> None:
        if self.worker is not None:
            QMessageBox.information(
                self, "처리 중", "현재 파일 처리가 끝날 때까지 기다려 주세요."
            )
            return
        project_id = self.project_combo.currentData()
        if project_id is None or not self.face_button.isEnabled():
            QMessageBox.warning(
                self,
                "선수 데이터 확인",
                "먼저 FM26 세이브를 현재 파서로 가져와 생성선수를 확인해 주세요.",
            )
            self._refresh_state()
            return

        faces_directory = self._default_faces_directory()
        if faces_directory is None:
            QMessageBox.warning(
                self,
                "faces 폴더 확인",
                "얼굴 원본 폴더를 자동으로 찾지 못했습니다.\n\n"
                "저장소 루트의 faces 또는 ~/faces에 이미지 원본을 준비해 주세요.\n\n"
                "다른 위치를 사용하려면 FM26_MANAGER_FACES_DIR 환경변수로 지정할 수 "
                "있습니다.",
            )
            return

        graphics_name = QFileDialog.getExistingDirectory(
            self,
            "빈 폴더 또는 기존 앱 페이스팩 폴더 선택",
            str(self._default_fm26_graphics_location()),
            QFileDialog.Option.ShowDirsOnly,
        )
        if not graphics_name:
            return
        output_directory = Path(graphics_name).expanduser().absolute()
        if output_directory.is_symlink() or not output_directory.is_dir():
            QMessageBox.warning(
                self,
                "저장 폴더 확인",
                "일반 폴더만 선택할 수 있습니다.",
            )
            return
        try:
            folder_has_files = next(output_directory.iterdir(), None) is not None
        except OSError as exc:
            QMessageBox.warning(
                self,
                "저장 폴더 확인",
                "선택한 폴더를 읽을 수 없습니다.\n\n{}".format(exc),
            )
            return
        if folder_has_files:
            config_path = output_directory / "config.xml"
            manifest_path = output_directory / "facepack_manifest.json"
            if (
                config_path.is_symlink()
                or manifest_path.is_symlink()
                or not config_path.is_file()
                or not manifest_path.is_file()
            ):
                QMessageBox.warning(
                    self,
                    "페이스팩 폴더 확인",
                    "비어 있지 않은 폴더는 이 앱이 만든 기존 페이스팩일 때만 "
                    "갱신할 수 있습니다.\n\nconfig.xml과 facepack_manifest.json이 "
                    "있는 기존 페이스팩을 선택하거나 새 빈 폴더를 선택해 주세요.",
                )
                return
        self.settings.setValue(
            "lastFacepackGraphicsDirectory", str(output_directory.parent)
        )

        self._start_facepack(
            int(project_id), faces_directory, output_directory
        )

    def _start_facepack(
        self,
        project_id: int,
        faces_directory: Path,
        output_directory: Path,
    ) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText("생성선수 페이스팩 준비 중…")
        self.statusBar().showMessage("페이스팩 만드는 중")
        self._append_log(
            "{} 이미지를 읽어 {} 페이스팩을 생성·갱신합니다.".format(
                faces_directory, output_directory
            )
        )
        self._set_busy(True)
        self.worker = FacepackWorker(
            self.service,
            project_id,
            faces_directory,
            output_directory,
            self,
        )
        self.worker.progress_changed.connect(self._on_progress)
        self.worker.completed.connect(self._on_facepack_completed)
        self.worker.failed.connect(self._on_facepack_failed)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()

    def _start_save_analysis(self, path: Path) -> None:
        if self.worker is not None:
            QMessageBox.information(self, "처리 중", "현재 파일 처리가 끝날 때까지 기다려 주세요.")
            return
        if not path.is_file():
            QMessageBox.warning(self, "세이브 확인", "선택한 FM26 세이브를 찾을 수 없습니다.")
            return
        if path.suffix.lower() != ".fm":
            QMessageBox.warning(self, "세이브 확인", "FM26 .fm 세이브 파일만 가져올 수 있습니다.")
            return
        project_id = self.project_combo.currentData()
        if project_id is None:
            QMessageBox.warning(self, "프로젝트 필요", "먼저 작업 프로젝트를 선택해 주세요.")
            return
        self.progress_bar.setValue(0)
        self.progress_label.setText("FM26 세이브 가져오기 시작…")
        self.statusBar().showMessage("{} 가져오는 중".format(path.name))
        self._append_log(
            "{} 세이브를 원본 수정 없이 읽어 이름 한글화·페이스팩용 데이터를 확인합니다.".format(
                path.name
            )
        )
        self._set_busy(True)
        self.worker = SaveImportWorker(self.service, int(project_id), path, self)
        self.worker.progress_changed.connect(self._on_progress)
        self.worker.completed.connect(self._on_import_completed)
        self.worker.failed.connect(self._on_import_failed)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()

    def _start_name_csv_export(self) -> None:
        if self.worker is not None:
            QMessageBox.information(self, "처리 중", "현재 파일 처리가 끝날 때까지 기다려 주세요.")
            return
        project_id = self.project_combo.currentData()
        source_path = self._koreanization_source_path
        if project_id is None or source_path is None or not source_path.is_file():
            QMessageBox.warning(
                self,
                "원본 세이브 확인",
                "먼저 이 프로젝트에서 FM26 세이브(.fm)를 가져와 주세요.",
            )
            self._refresh_state()
            return
        self.progress_bar.setValue(0)
        self.progress_label.setText("선수 이름 CSV 준비 중…")
        self.statusBar().showMessage("선수 이름 CSV 만드는 중")
        self._append_log(
            "{}에서 한글화되지 않은 전체 선수 이름과 적용 가능한 번역 CSV를 만듭니다.".format(
                source_path.name
            )
        )
        self._set_busy(True)
        self.worker = NameCSVExportWorker(
            self.service, int(project_id), source_path, self
        )
        self.worker.progress_changed.connect(self._on_progress)
        self.worker.completed.connect(self._on_name_csv_export_completed)
        self.worker.failed.connect(self._on_name_csv_export_failed)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()

    def _choose_koreanized_save_output(self) -> None:
        self._choose_koreanized_save_destination(None)

    def _choose_translation_csv(self) -> None:
        if self.worker is not None:
            QMessageBox.information(self, "처리 중", "현재 파일 처리가 끝날 때까지 기다려 주세요.")
            return
        default_directory = str(
            self.settings.value("lastTranslationCSVDirectory", "")
            or self.paths.export_dir
        )
        file_name, _ = QFileDialog.getOpenFileName(
            self,
            "번역한 선수 이름 CSV 선택",
            default_directory,
            "CSV 파일 (*.csv)",
        )
        if not file_name:
            return
        csv_path = Path(file_name).expanduser()
        self.settings.setValue("lastTranslationCSVDirectory", str(csv_path.parent))
        self._choose_koreanized_save_destination(csv_path)

    def _choose_koreanized_save_destination(
        self, translation_csv_path: Optional[Path]
    ) -> None:
        if self.worker is not None:
            QMessageBox.information(self, "처리 중", "현재 파일 처리가 끝날 때까지 기다려 주세요.")
            return
        project_id = self.project_combo.currentData()
        source_path = self._koreanization_source_path
        if project_id is None or source_path is None or not source_path.is_file():
            QMessageBox.warning(
                self,
                "원본 세이브 확인",
                "먼저 이 프로젝트에서 FM26 세이브(.fm)를 가져와 주세요.",
            )
            self._refresh_state()
            return

        suffix = "_번역CSV한글화.fm" if translation_csv_path is not None else "_선수한글화.fm"
        default_output = source_path.with_name("{}{}".format(source_path.stem, suffix))
        file_name, _ = QFileDialog.getSaveFileName(
            self,
            "새 한글화 FM26 세이브 저장 — 원본은 수정하지 않습니다",
            str(default_output),
            "FM26 세이브 (*.fm)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not file_name:
            return

        output_path = Path(file_name).expanduser()
        if output_path.suffix == "":
            output_path = output_path.with_suffix(".fm")
        elif output_path.suffix.lower() != ".fm":
            QMessageBox.warning(
                self,
                "확장자 확인",
                "한글화 세이브는 .fm 확장자로 저장해 주세요.",
            )
            return

        try:
            same_path = source_path.resolve() == output_path.resolve()
        except OSError:
            same_path = source_path.absolute() == output_path.absolute()
        if same_path:
            QMessageBox.warning(
                self,
                "원본 보호",
                "원본 FM26 세이브에 덮어쓸 수 없습니다. 다른 이름을 선택해 주세요.",
            )
            return

        overwrite = False
        if output_path.exists():
            answer = QMessageBox.warning(
                self,
                "기존 세이브 덮어쓰기",
                "이미 같은 이름의 파일이 있습니다.\n\n{}\n\n"
                "이 출력 파일을 덮어쓸까요? 가져온 원본 세이브는 변경되지 않습니다.".format(
                    output_path
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            overwrite = True

        self.settings.setValue("lastSaveDirectory", str(output_path.parent))
        self._start_koreanized_save(
            int(project_id), source_path, output_path, overwrite=overwrite,
            translation_csv_path=translation_csv_path,
        )

    def _start_koreanized_save(
        self,
        project_id: int,
        source_path: Path,
        output_path: Path,
        *,
        overwrite: bool,
        translation_csv_path: Optional[Path] = None,
    ) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText(
            "번역 CSV 적용 준비 중…"
            if translation_csv_path is not None
            else "선수 이름 한글화 준비 중…"
        )
        self.statusBar().showMessage("새 한글화 세이브 만드는 중")
        self._append_log(
            "{} 원본은 유지하고 {}{} 한글화 세이브를 만듭니다.".format(
                source_path.name,
                "번역 CSV를 반영한 " if translation_csv_path is not None else "",
                output_path.name,
            )
        )
        self._set_busy(True)
        self.worker = KoreanizeSaveWorker(
            self.service,
            project_id,
            source_path,
            output_path,
            overwrite,
            translation_csv_path,
            self,
        )
        self.worker.progress_changed.connect(self._on_progress)
        self.worker.completed.connect(self._on_koreanization_completed)
        self.worker.failed.connect(self._on_koreanization_failed)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()

    def _set_busy(self, busy: bool) -> None:
        self.save_analysis_button.setEnabled(not busy)
        self.save_import_action.setEnabled(not busy)
        self.project_combo.setEnabled(not busy)
        self.new_project_button.setEnabled(not busy)
        self.new_project_action.setEnabled(not busy)
        self.manage_project_button.setEnabled(not busy)
        self.reset_project_action.setEnabled(not busy)
        self.delete_project_action.setEnabled(not busy)
        if busy:
            self.export_names_button.setEnabled(False)
            self.apply_translation_button.setEnabled(False)
            self.face_button.setEnabled(False)

    def _on_progress(self, percent: int, message: str) -> None:
        self.progress_bar.setValue(percent)
        self.progress_label.setText(message)
        self.statusBar().showMessage(message)

    def _on_import_completed(self, result: ImportSummary) -> None:
        self.progress_bar.setValue(100)
        if result.skipped:
            message = "동일한 파일이 이미 처리되어 다시 저장하지 않았습니다."
        else:
            message = (
                "완료: 전체 {total:,}명 · 신규 {new:,}명 · 변경 {changed:,}명"
            ).format(
                total=result.total_count,
                new=result.new_count,
                changed=result.changed_count,
            )
        self.progress_label.setText(message)
        self.statusBar().showMessage("가져오기 완료", 8000)
        self._append_log(message)
        if not result.skipped:
            self._append_log(
                "활성 선수 레코드 {expected:,}명의 고유번호·성별을 가져왔습니다. "
                "이름 확인 {named:,}명.".format(
                    expected=result.expected_player_count,
                    named=result.field_coverage.get("original_name", 0),
                )
            )
            self._append_log(
                "세이브 내부 분류: 선수 {actual:,}명 · 선수·스태프 겸업 {both:,}명 · "
                "아직 실체화되지 않은 가상 슬롯 {virtual:,}명".format(
                    actual=result.decoded_actual_player_count,
                    both=result.decoded_player_and_non_player_count,
                    virtual=result.decoded_virtual_player_count,
                )
            )
            if result.unresolved_player_count:
                self._append_log(
                    "이름 미해석 활성 선수 {active:,}명은 UID·성별만 보관해 "
                    "전체 CSV에 포함합니다. 이름 없는 생성선수는 한글화와 얼굴 "
                    "배정에서 제외합니다. "
                    "가상 슬롯 제외 {virtual:,}명.".format(
                        virtual=result.decoded_virtual_player_count,
                        active=result.unresolved_player_count,
                    )
                )
            coverage = result.field_coverage
            self._append_log(
                "기능 데이터 확인: 고유번호 {uid:,}/{total:,} · 이름 {name:,}/{total:,} · "
                "주국적 {nation:,}/{total:,} · 성별 코드 {gender:,}/{total:,} · "
                "인종 코드 {ethnicity:,}/{total:,} · "
                "생성선수 판별 {generated:,}/{total:,}".format(
                    uid=coverage.get("unique_id", 0),
                    name=coverage.get("original_name", 0),
                    total=result.decoded_player_count,
                    nation=coverage.get("nationality", 0),
                    gender=coverage.get("gender_code", 0),
                    ethnicity=coverage.get("ethnicity_code", 0),
                    generated=coverage.get("is_generated", 0),
                )
            )
            not_mapped = [
                label
                for key, label in (
                    ("unique_id", "고유번호"),
                    ("original_name", "이름"),
                    ("nationality", "국적"),
                    ("gender_code", "성별 코드"),
                    ("ethnicity_code", "인종 코드"),
                    ("is_generated", "생성선수 판별"),
                )
                if coverage.get(key, 0) == 0
            ]
            if not_mapped:
                self._append_log(
                    "확인하지 못한 필수 데이터: {}".format(", ".join(not_mapped))
                )
        if result.output_csv:
            self._append_log("CSV: {}".format(result.output_csv))
            self._append_log("JSON: {}".format(result.output_json))
        self._refresh_state()

    def _on_import_failed(self, message: str, details: str) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText("오류: {}".format(message))
        self.statusBar().showMessage("파일 처리 실패", 8000)
        self._append_log("오류: {}".format(message))
        self._append_log(details.rstrip())
        QMessageBox.critical(self, "파일 처리 실패", message)
        self._refresh_state()

    def _on_name_csv_export_completed(self, result: NameCSVExportSummary) -> None:
        self.progress_bar.setValue(100)
        message = "완료: 미한글 선수 {total:,}명 · 번역 CSV 대상 {english:,}명".format(
            total=result.total_player_count,
            english=result.english_translation_count,
        )
        self.progress_label.setText(message)
        self.statusBar().showMessage("선수 이름 CSV 생성 완료", 10000)
        self._append_log(message)
        self._append_log("미한글 선수 목록 CSV: {}".format(result.all_names_path))
        self._append_log(
            "수동 번역용 CSV: {}".format(result.english_translation_path)
        )
        QMessageBox.information(
            self,
            "선수 이름 CSV 생성 완료",
            (
                "CSV 두 개를 만들었습니다.\n\n"
                "한글화되지 않은 이름 있는 선수: {total:,}명\n"
                "이름·성·호칭 번역 적용 가능: {english:,}명\n"
                "사용자 지정 이름 보존 제외: {preserved:,}명\n\n"
                "untranslated_name_translation.csv에서 korean_first_name, "
                "korean_surname, korean_common_name 열만 채우세요. "
                "일부 행만 번역해도 됩니다.\n\n"
                "번역이 끝나면 앱의 ‘번역 CSV 적용하기’를 누르세요."
            ).format(
                total=result.total_player_count,
                english=result.english_translation_count,
                preserved=result.preserved_custom_name_count,
            ),
        )
        self._refresh_state()

    def _on_name_csv_export_failed(self, message: str, details: str) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText("선수 이름 CSV 생성 실패")
        self.statusBar().showMessage("선수 이름 CSV 생성 실패", 10000)
        self._append_log("오류: {}".format(message))
        self._append_log(details.rstrip())
        QMessageBox.critical(self, "선수 이름 CSV 생성 실패", message)
        self._refresh_state()

    def _on_koreanization_completed(self, result: KoreanizedSaveSummary) -> None:
        self.progress_bar.setValue(100)
        message = (
            "완료: 한글화 {translated:,}명 · 이미 한글 {already:,}명 · "
            "처리하지 못함 {unsupported:,}명"
        ).format(
            translated=result.translated_count,
            already=result.already_korean_count,
            unsupported=result.unsupported_count,
        )
        self.progress_label.setText(message)
        self.statusBar().showMessage("한글화 세이브 생성 완료", 10000)
        self._append_log(message)
        if result.already_korean_count:
            self._append_log(
                "이미 한글인 이름: {:,}명".format(result.already_korean_count)
            )
        if result.preserved_custom_name_count:
            self._append_log(
                "사용자 지정 이름 보존: {:,}명".format(
                    result.preserved_custom_name_count
                )
            )
        self._append_log(
            "[상세] 이름 문자열 {:,}개 수정 · 이름 참조 {:,}건 변경 · "
            "통용명 대신 이름·성 사용 {:,}명".format(
                result.rewritten_name_object_count,
                result.redirected_reference_count,
                result.cleared_full_name_count,
            )
        )
        self._append_log("새 FM26 세이브: {}".format(result.output_path))
        if not result.database_updated:
            self._append_log(
                "경고: 새 세이브는 정상 생성됐지만 SQLite 한글 이름 사전 갱신에 실패했습니다."
            )
        self._append_log(
            "구조 재검증을 통과했습니다. FM26에서 이 세이브를 열어 이름을 최종 확인해 주세요."
        )
        QMessageBox.information(
            self,
            "한글화 세이브 생성 완료",
            (
                "새 FM26 세이브를 만들었습니다.\n\n"
                "한글화 대상 선수: {target:,}명\n"
                "세이브 이름 참조 미해석 제외: {unresolved:,}명\n"
                "한글화 완료: {translated:,}명\n"
                "이미 한글: {already:,}명\n"
                "사용자 지정 이름 보존: {preserved:,}명\n"
                "처리하지 못함: {unsupported:,}명\n"
                "원문 유지: {unchanged:,}명\n\n"
                "저장 위치: {output}\n\n"
                "파일 구조 검증은 통과했습니다. FM26의 ‘게임 불러오기’에서 "
                "새 세이브를 열어 선수 이름을 최종 검증해 주세요.\n"
                "가져온 원본 세이브는 변경되지 않았습니다."
            ).format(
                translated=result.translated_count,
                target=result.target_count,
                unresolved=result.unresolved_name_count,
                already=result.already_korean_count,
                preserved=result.preserved_custom_name_count,
                unsupported=result.unsupported_count,
                unchanged=result.unchanged_count,
                output=result.output_path,
            ),
        )
        self._refresh_state()

    def _on_koreanization_failed(self, message: str, details: str) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText("한글화 세이브 생성 실패")
        self.statusBar().showMessage("한글화 세이브 생성 실패", 10000)
        self._append_log("오류: {}".format(message))
        self._append_log("실패했지만 가져온 원본 FM26 세이브는 변경되지 않았습니다.")
        self._append_log(details.rstrip())
        QMessageBox.critical(
            self,
            "한글화 세이브 생성 실패",
            "{}\n\n가져온 원본 FM26 세이브는 변경되지 않았습니다.".format(message),
        )
        self._refresh_state()

    def _on_facepack_completed(self, result: FacepackSummary) -> None:
        self.progress_bar.setValue(100)
        message = (
            "완료: 대상 {target:,}명 · 기존 배정 유지 {preserved:,}명 · "
            "새 배정 {new:,}명 · 미배정 {unassigned:,}명"
        ).format(
            target=result.target_count,
            preserved=result.preserved_count,
            new=result.newly_assigned_count,
            unassigned=result.unassigned_count,
        )
        self.progress_label.setText(message)
        self.statusBar().showMessage("페이스팩 생성 완료", 10000)
        self._append_log(message)
        self._append_log(
            "원본 이미지 {catalog:,}장 · 출력 이미지 {output:,}장 · "
            "원본 내용 중복 {duplicates:,}건".format(
                catalog=result.catalog_image_count,
                output=result.image_count,
                duplicates=result.duplicate_source_count,
            )
        )
        if result.incremental:
            self._append_log(
                "증분 갱신: 기존 이미지 유지 {retained:,}장 · 이번에 복사 {copied:,}장".format(
                    retained=result.retained_image_count,
                    copied=result.copied_image_count,
                )
            )
        else:
            self._append_log(
                "새 페이스팩 이미지 복사: {:,}장".format(result.copied_image_count)
            )
        self._append_log(
            "이미지 검사: 캐시 사용 {cache:,}장 · 새 해시 계산 {hashed:,}장".format(
                cache=result.cache_hits,
                hashed=result.hashed_count,
            )
        )
        self._append_log("페이스팩: {}".format(result.output_directory))
        self._append_log("config.xml: {}".format(result.config_path))
        self._append_log("배정 기록: {}".format(result.manifest_path))
        self._append_log(
            "전체 출력 크기: {:,.1f} MB · 이번 복사: {:,.1f} MB".format(
                result.output_size / (1024 * 1024),
                result.copied_size / (1024 * 1024),
            )
        )
        if result.unassigned_count:
            detail = (
                "이미지가 부족해 {unassigned:,}명은 배정하지 못했습니다.\n"
                "다른 이미지를 faces 폴더에 추가한 뒤 다시 만들어 주세요.\n\n"
            ).format(unassigned=result.unassigned_count)
        else:
            detail = (
                "기존 얼굴은 그대로 잠그고 얼굴이 없는 "
                "신규 대상에게만 배정했습니다.\n\n"
            )
        QMessageBox.information(
            self,
            "페이스팩 생성 완료",
            (
                "페이스팩을 만들었습니다.\n\n"
                "대상 생성선수: {target:,}명\n"
                "페이스팩 전체 이미지: {images:,}장\n"
                "이번에 복사한 이미지: {copied:,}장\n"
                "{detail}"
                "저장 위치: {output}\n"
                "config.xml: {config}"
            ).format(
                target=result.target_count,
                images=result.image_count,
                copied=result.copied_image_count,
                detail=detail,
                output=result.output_directory,
                config=result.config_path,
            ),
        )
        self._refresh_state()

    def _on_facepack_failed(self, message: str, details: str) -> None:
        self.progress_bar.setValue(0)
        self.progress_label.setText("페이스팩 생성 실패")
        self.statusBar().showMessage("페이스팩 생성 실패", 10000)
        self._append_log("오류: {}".format(message))
        self._append_log(details.rstrip())
        QMessageBox.critical(
            self,
            "페이스팩 생성 실패",
            "{}\n\n기존 폴더는 덮어쓰지 않았습니다.".format(message),
        )
        self._refresh_state()

    def _on_worker_finished(self) -> None:
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()
        self._set_busy(False)
        self._refresh_state()

    def _append_log(self, message: str) -> None:
        time_text = datetime.now().strftime("%H:%M:%S")
        self.message_log.appendPlainText("[{}] {}".format(time_text, message))

    def _open_export_folder(self) -> None:
        project_id = self.project_combo.currentData()
        if project_id is None:
            return
        project = self.database.get_project(int(project_id))
        folder = self.paths.export_dir / safe_project_folder(project.name) / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.warning(self, "폴더 열기 실패", str(folder))

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            "FM26 생성선수 관리자",
            "FM26 생성선수 관리자 {}\n\n".format(__version__)
            + "FM26 .fm 세이브에서 생성선수의 고유번호·이름·주국적·"
            "성별 코드·인종 코드와 생성 여부를 확인합니다.\n"
            "전체 선수 중 한글이 아닌 이름을 CSV로 내보내고 안전한 번역만 새 세이브에 "
            "검증해 반영합니다. 페이스팩은 기존 얼굴을 잠근 채 얼굴 없는 생성선수에게만 추가합니다.",
        )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        urls = event.mimeData().urls()
        if (
            urls
            and urls[0].isLocalFile()
            and Path(urls[0].toLocalFile()).suffix.lower() == ".fm"
        ):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if not urls or not urls[0].isLocalFile():
            return
        path = Path(urls[0].toLocalFile())
        if path.suffix.lower() == ".fm":
            self._start_save_analysis(path)
            event.acceptProposedAction()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(
                self, "처리 중", "데이터 손상을 막기 위해 파일 처리가 끝난 뒤 종료해 주세요."
            )
            event.ignore()
            return
        event.accept()

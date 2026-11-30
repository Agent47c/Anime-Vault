"""Confirm episode identities for files already downloaded as a pack."""
import re

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QHBoxLayout, QWidget

from app.core.downloads import confirm_pack_episodes
from app.ui.io_task import start


class DownloadEpisodeAssignment(QDialog):
    dispose_on_leave = True

    def __init__(self, parent, transfer):
        super().__init__(parent)
        self.transfer = transfer
        self.inputs = {}
        self.setObjectName('downloads_page')
        self.setWindowTitle('Confirm episode assignments')
        layout = QVBoxLayout(self)
        title = QLabel(transfer['anime'])
        title.setTextFormat(Qt.PlainText)
        title.setObjectName('transfer_heading')
        layout.addWidget(title)
        season = transfer.get('season')
        hint = QLabel(f"{'Season %02d' % season if season else 'Episodes'} · Enter the library episode numbers for each video. Leave a field blank to keep that video in Downloads.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        fields = QVBoxLayout(content)
        for name in transfer['files']:
            label = QLabel(name)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            numbers = transfer.get('suggestions', {}).get(name, [])
            edit = QLineEdit(', '.join(map(str, numbers)))
            edit.setPlaceholderText('e.g. 1 or 1–2')
            edit.setAccessibleName('Episode numbers for '+name)
            label.setBuddy(edit)
            fields.addWidget(label)
            fields.addWidget(edit)
            self.inputs[name] = edit
        fields.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        actions.addStretch()
        self.save = QPushButton('Confirm assignments')
        self.save.setProperty('accent', True)
        self.save.clicked.connect(self.apply)
        actions.addWidget(self.save)
        layout.addLayout(actions)
        self.refresh_home_style()

    def refresh_home_style(self):
        from app.ui.transfer_style import qss
        self.setStyleSheet(qss('downloads_page'))

    def apply(self):
        assignments = {}
        for name, field in self.inputs.items():
            value = field.text().strip()
            if not value:
                continue
            numbers = []
            for part in value.split(','):
                match = re.fullmatch(r'\s*(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?\s*', part)
                if not match or not 1 <= int(match[1]) <= int(match[2] or match[1]) <= 9999:
                    self.status.setText('Enter a number or an increasing episode range for each video.')
                    field.setFocus()
                    return
                numbers.extend(range(int(match[1]), int(match[2] or match[1])+1))
            assignments[name] = numbers
        if not assignments:
            self.status.setText('Assign an episode to at least one video.')
            return
        start(self, lambda: confirm_pack_episodes(self.transfer['job_id'], assignments), lambda _: self.accept())

"""Mobile pairing and HTTPS controls in desktop Settings."""
import shutil
from io import BytesIO
from pathlib import Path

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QSpinBox, QVBoxLayout, QWidget

from app.core import mobile_connection as mobile
from app.ui.components.settings_switch import SettingsSwitch


class MobileConnectionSettings(QObject):
    apply_requested = pyqtSignal(object)

    def __init__(self, page, box):
        super().__init__(page)
        self.page = page
        self.ca_path = ''
        self.active_settings = None
        try:
            settings = mobile.load_settings()
            error = ''
        except (ValueError, OSError, TypeError):
            settings = mobile.MobileSettings(host=mobile.detect_ip())
            error = 'Saved mobile settings could not be read. Set up the connection again.'
        self.initial_settings = settings

        guide = QLabel('Keep your phone and PC on the same local network. In the Anime Vault Android app, tap Scan pairing QR and scan the code here.')
        guide.setObjectName('settings_hint')
        guide.setWordWrap(True)
        box.addWidget(guide)
        self.listener_status = QLabel('Mobile connections are off.')
        self.listener_status.setObjectName('settings_label')
        self.status = QLabel(error)
        for label in (self.listener_status, self.status):
            label.setWordWrap(True)
            label.setTextFormat(Qt.PlainText)
            box.addWidget(label)
        self.status.setObjectName('settings_hint')
        self.qr = QLabel()
        self.qr.setAccessibleName('Mobile pairing QR code')
        self.qr.hide()
        box.addWidget(self.qr, alignment=Qt.AlignHCenter)
        self.start_qr = page._button('Enable QR pairing', self._enable_qr, primary=True)
        box.addWidget(self.start_qr, alignment=Qt.AlignLeft)
        manual = QWidget()
        manual_box = QVBoxLayout(manual)
        manual_box.setContentsMargins(0, 0, 0, 0)
        manual.hide()
        toggle = page._button('Manual setup', lambda checked: manual.setVisible(checked))
        toggle.setCheckable(True)
        box.addSpacing(12)
        box.addWidget(toggle, alignment=Qt.AlignLeft)
        box.addWidget(manual)
        box = manual_box
        manual_help = QLabel('Enter the IP or hostname, port, and code on the phone. For a local certificate, export and install the active CA on Android. Expo Go requires a certificate it already trusts.')
        manual_help.setWordWrap(True)
        manual_help.setObjectName('settings_hint')
        box.addWidget(manual_help)
        self.enabled = SettingsSwitch(settings.enabled)
        page._row(box, 'Enable mobile connections', 'Allow paired phones on your local network.', self.enabled)

        self.host = self._field(box, 'PC IPv4 address', settings.host, 'The local address the desktop API listens on.',
                                ('Detect IP', self._detect_ip))
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(settings.port)
        page._row(box, 'Port', 'Enter this number separately on your phone. The default is 8766.', self.port)
        self.server_name = self._field(box, 'HTTPS host name', settings.server_name,
                                       'Optional. Use the DNS name on an existing certificate.')
        self.address = self._field(box, 'IP address or hostname for your phone', settings.server_name or settings.host,
                                   'Copy this value into the PC IP address field on your phone.',
                                   ('Copy address', lambda: self._copy(self.address, 'Address copied.')))
        self.address.setReadOnly(True)
        self.code = self._field(box, 'Pairing code', settings.pairing_code, 'Eight characters using letters and numbers.',
                                ('Copy code', lambda: self._copy(self.code, 'Pairing code copied.')))
        self.code.setEchoMode(QLineEdit.Password)
        self.code.setReadOnly(True)
        self._actions(box, ('Show code', self._toggle_code), ('Generate code', self._generate_code))

        self.certificate = self._field(box, 'HTTPS certificate', settings.certificate, '',
                                       ('Browse…', lambda: self._choose_file(self.certificate)))
        self.private_key = self._field(box, 'HTTPS private key', settings.private_key, '',
                                       ('Browse…', lambda: self._choose_file(self.private_key)))
        self.ca_path = settings.ca_certificate
        self._actions(box, ('Create local HTTPS certificate', self._create_certificate),
                      ('Export phone CA certificate…', self._export_ca))
        note = QLabel('If the phone still cannot connect after Ready to pair, check that Windows Firewall allows this port on the Private network profile.')
        note.setObjectName('settings_hint')
        note.setWordWrap(True)
        box.addWidget(note)
        box.addSpacing(10)
        box.addWidget(page._button('Apply mobile settings', self._apply, primary=True), alignment=Qt.AlignLeft)
        for signal in (self.host.textChanged, self.server_name.textChanged):
            signal.connect(self._update_address)

    def _field(self, box, title, value, hint, action=None):
        field = QLineEdit(value)
        field.setAccessibleName(title)
        field.setMinimumWidth(165)
        if action:
            control = QWidget()
            row = QHBoxLayout(control)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(field)
            row.addWidget(self.page._button(*action))
        else:
            control = field
        self.page._row(box, title, hint, control)
        return field

    def _actions(self, box, *actions):
        row = QHBoxLayout()
        for action in actions:
            row.addWidget(self.page._button(*action))
        row.addStretch()
        box.addLayout(row)

    def _settings(self):
        return mobile.MobileSettings(self.enabled.isChecked(), self.host.text().strip(), self.port.value(),
                                     self.server_name.text().strip(), self.code.text(), self.certificate.text().strip(),
                                     self.private_key.text().strip(), self.ca_path)

    def _update_address(self):
        self.address.setText(self.server_name.text().strip() or self.host.text().strip())

    def _copy(self, field, message):
        if field.text():
            QApplication.clipboard().setText(field.text())
            self.status.setText(message)

    def _toggle_code(self):
        showing = self.code.echoMode() == QLineEdit.Normal
        self.code.setEchoMode(QLineEdit.Password if showing else QLineEdit.Normal)
        self.sender().setText('Show code' if showing else 'Hide code')

    def _detect_ip(self):
        address = mobile.detect_ip()
        if address:
            self.host.setText(address)
        else:
            self.status.setText('Could not detect an address. Enter the PC’s private IPv4 address.')

    def _generate_code(self):
        self.code.setText(mobile.new_code())
        self.status.setText('New pairing code generated. Apply mobile settings to use it.')

    def _choose_file(self, field):
        filename, _ = QFileDialog.getOpenFileName(self.page, field.accessibleName(), field.text(), 'PEM files (*.pem *.crt *.key);;All files (*)')
        if filename:
            field.setText(filename)
            self.ca_path = ''

    def _create_certificate(self):
        try:
            cert, key, self.ca_path = mobile.create_certificate(self.host.text().strip())
        except (ValueError, OSError, ImportError) as error:
            self.status.setText(f'Could not create the certificate. {error}')
            return False
        self.certificate.setText(cert)
        self.private_key.setText(key)
        self.server_name.clear()
        self.status.setText('Certificate created. Enable mobile connections and apply the settings before exporting the phone CA.')
        return True

    def _enable_qr(self):
        if not self.host.text().strip():
            self._detect_ip()
        if not self.certificate.text().strip() and not self._create_certificate():
            return
        self.enabled.setChecked(True)
        self._apply()

    def _export_ca(self):
        if not self.ca_path:
            self.status.setText('Create a local HTTPS certificate first.')
            return
        if self.active_settings != self._settings():
            self.status.setText('Enable mobile connections and apply the current settings before exporting the phone CA.')
            return
        if not Path(self.ca_path).is_file():
            self.status.setText('The active phone CA is missing. Create and apply a new certificate.')
            return
        filename, _ = QFileDialog.getSaveFileName(self.page, 'Export phone CA certificate', 'anime-vault-active-ca.cer', 'CA certificate (*.cer)')
        if filename:
            try:
                shutil.copyfile(self.ca_path, filename)
            except OSError as error:
                self.status.setText(f'Could not export the phone certificate. {error}')
            else:
                self.status.setText('CA certificate exported. Install it on your phone as a CA certificate.')

    def _apply(self):
        if self.enabled.isChecked() and not self.code.text():
            self.code.setText(mobile.new_code())
        self.apply_requested.emit(self._settings())

    def report_connection(self, settings):
        self.active_settings = settings if settings and settings.enabled else None
        self.listener_status.setText('Ready to pair. Scan this QR in Anime Vault.' if self.active_settings else 'Mobile connections are off.')
        self.start_qr.setVisible(self.active_settings is None)
        self.qr.clear()
        self.qr.hide()
        if self.active_settings:
            try:
                import qrcode
                with BytesIO() as png:
                    qrcode.make(mobile.pairing_payload(self.active_settings), box_size=5).save(png, format='PNG')
                    image = QPixmap()
                    image.loadFromData(png.getvalue(), 'PNG')
                self.qr.setPixmap(image)
                self.qr.show()
            except (ValueError, OSError, ImportError):
                self.listener_status.setText('The connection is active. QR unavailable. Use Manual setup.')

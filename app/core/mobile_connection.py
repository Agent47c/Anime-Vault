"""Per-PC settings and local certificates for the mobile companion."""
import ipaddress
import json
import os
import re
import secrets
import socket
import string
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from app import db

LAN_NETWORKS = tuple(map(ipaddress.IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8')))
PAIRING_CODE_PATTERN = r'^(?=.*[A-Z])(?=.*[0-9])[A-Z0-9]{8}$'


def is_lan(host):
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False
    return any(address in network for network in LAN_NETWORKS)


@dataclass(frozen=True)
class MobileSettings:
    enabled: bool = False
    host: str = ''
    port: int = 8766
    server_name: str = ''
    pairing_code: str = ''
    certificate: str = ''
    private_key: str = ''
    ca_certificate: str = ''

    @property
    def address(self):
        return f'https://{self.server_name or self.host}:{self.port}' if self.host else ''

    def validate(self):
        if not self.enabled:
            return
        if not is_lan(self.host):
            raise ValueError('Enter the PC’s private IPv4 address.')
        if not 1 <= self.port <= 65535:
            raise ValueError('Enter a port between 1 and 65535.')
        if self.server_name and not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*', self.server_name):
            raise ValueError('Enter a HTTPS host name without a scheme, path, or port.')
        if not re.fullmatch(PAIRING_CODE_PATTERN, self.pairing_code):
            raise ValueError('Generate an eight-character pairing code before enabling mobile connections.')
        if not Path(self.certificate).is_file() or not Path(self.private_key).is_file():
            raise ValueError('Create a local certificate or choose an existing certificate and private key.')
        if self.ca_certificate:
            from cryptography import x509
            from cryptography.exceptions import InvalidSignature
            try:
                leaf = x509.load_pem_x509_certificate(Path(self.certificate).read_bytes())
                authority = x509.load_der_x509_certificate(Path(self.ca_certificate).read_bytes())
                leaf.verify_directly_issued_by(authority)
                addresses = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                if (self.server_name and self.server_name != self.host) or ipaddress.IPv4Address(self.host) not in addresses.get_values_for_type(x509.IPAddress):
                    raise ValueError('IP address does not match the certificate.')
            except (OSError, ValueError, InvalidSignature, x509.ExtensionNotFound) as error:
                raise ValueError('The local certificate or phone CA does not match these settings. Create a new local certificate and apply it before exporting the CA.') from error


def detect_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            # Ask the OS which local address it would use. This sends no packet.
            route.connect(('192.0.2.1', 9))
            return route.getsockname()[0]
    except OSError:
        return ''


def load_settings():
    path = db.DATA_DIR / 'mobile-connection.json'
    if path.exists():
        settings = MobileSettings(**json.loads(path.read_text(encoding='utf-8')))
    else:
        host = os.getenv('ANIMEVAULT_MOBILE_HOST', '')
        settings = MobileSettings(bool(host), host or detect_ip(), int(os.getenv('ANIMEVAULT_MOBILE_PORT', '8766')),
                                  pairing_code=os.getenv('ANIMEVAULT_MOBILE_PAIRING_CODE', '').upper(),
                                  certificate=os.getenv('ANIMEVAULT_MOBILE_CERT', ''),
                                  private_key=os.getenv('ANIMEVAULT_MOBILE_KEY', ''))
    if (settings.enabled or settings.pairing_code) and not re.fullmatch(PAIRING_CODE_PATTERN, settings.pairing_code):
        settings = replace(settings, pairing_code=new_code())
        save_settings(settings)
    return settings


def save_settings(settings):
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = db.DATA_DIR / 'mobile-connection.json'
    temporary = target.with_suffix('.tmp')
    try:
        temporary.write_text(json.dumps(asdict(settings), indent=2), encoding='utf-8')
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def new_code():
    while True:
        code = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
        if re.fullmatch(PAIRING_CODE_PATTERN, code):
            return code


def pairing_payload(settings):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    certificate = x509.load_pem_x509_certificate(Path(settings.certificate).read_bytes())
    return json.dumps({'app': 'anime-vault', 'v': 1, 'host': settings.host,
                       'port': settings.port, 'code': settings.pairing_code,
                       'sha256': certificate.fingerprint(hashes.SHA256()).hex()}, separators=(',', ':'))


def create_certificate(host):
    if not is_lan(host):
        raise ValueError('Enter the PC’s private IPv4 address first.')
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Anime Vault LAN CA')])
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])

    def builder(subject, public_key):
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
                .public_key(public_key).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)))

    ca = (builder(ca_name, ca_key.public_key()).not_valid_after(now + timedelta(days=3650))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    server = (builder(server_name, server_key.public_key()).not_valid_after(now + timedelta(days=365))
              .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address(host))]), critical=False)
              .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
              .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
              .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
              .sign(ca_key, hashes.SHA256()))
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='mobile-tls-', dir=db.DATA_DIR))
    certificate, private_key, public_ca = (directory / name for name in ('server.pem', 'server-key.pem', 'anime-vault-ca.cer'))
    certificate.write_bytes(server.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(server_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    public_ca.write_bytes(ca.public_bytes(serialization.Encoding.DER))
    return str(certificate), str(private_key), str(public_ca)

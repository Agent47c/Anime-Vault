"""Selected-site Chrome native-messaging host. Never registers a URL protocol."""
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from app import db
from app.core.magnet_capture import validate,enqueue

HOST='com.animevault.capture'
ROOT=Path(__file__).resolve().parents[2]
HOST_EXE='AnimeVaultChromeHost.exe'


def origin(url):
    from urllib.parse import urlsplit
    value=urlsplit(url)
    if value.scheme not in ('http','https') or not value.hostname or '*' in value.hostname or value.username or value.password:
        raise ValueError('Choose an http/https search website without URL credentials.')
    port=value.port
    host=value.hostname.lower()
    if ':' in host: host='['+host+']'
    suffix=':'+str(port) if port and port!={'http':80,'https':443}[value.scheme] else ''
    return value.scheme+'://'+host+suffix


def _write_launcher(directory):
    launcher=directory/'host.cmd'
    if getattr(sys,'frozen',False):
        from app import __version__
        desktop=Path(sys.executable)
        bundled_host=desktop.parent/'bridge'/HOST_EXE
        host=directory/__version__/HOST_EXE
        if not host.is_file():
            host.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=host.parent) as staging:
                candidate=Path(staging)/HOST_EXE
                shutil.copyfile(bundled_host,candidate)
                try:
                    candidate.replace(host)
                except PermissionError:
                    if not host.is_file():
                        raise
        args=[str(host),'--desktop',str(desktop)]
    else:
        args=[sys.executable,str(ROOT/'chrome_magnet_host.py')]
    # Only fixed local launcher paths and Chrome's extension-origin arguments
    # enter cmd.exe. Magnet/site data travels exclusively in framed stdin JSON.
    quoted=[]
    for arg in args:
        if any(c in arg for c in '\r\n"'): raise ValueError('The launcher path cannot contain quotes or line breaks.')
        quoted.append('"'+arg.replace('%','%%')+'"')
    command='@echo off\nchcp 65001 >nul\n'+' '.join(quoted)+' %*\n'
    if not launcher.is_file() or launcher.read_text(encoding='utf-8')!=command:
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            candidate=Path(staging)/launcher.name
            candidate.write_text(command,encoding='utf-8')
            candidate.replace(launcher)
    return launcher


def refresh_installed_launcher():
    """Move an existing Chrome registration off the installed GUI executable."""
    if sys.platform!='win32' or not getattr(sys,'frozen',False):
        return
    directory=db.DATA_DIR/'chrome-bridge'
    if (directory/'host.json').is_file() and db.get_state('chrome.capture_extension'):
        _write_launcher(directory)


def register(extension_id):
    if sys.platform!='win32': raise ValueError('The Chrome bridge currently supports Windows.')
    if not re.fullmatch('[a-p]{32}',extension_id):
        raise ValueError('Paste the 32-character extension ID shown at chrome://extensions.')
    directory=db.DATA_DIR/'chrome-bridge'
    directory.mkdir(parents=True,exist_ok=True)
    launcher=_write_launcher(directory)
    manifest={'name':HOST,'description':'Anime Vault selected-site magnet bridge','path':str(launcher.resolve()),
              'type':'stdio','allowed_origins':['chrome-extension://'+extension_id+'/']}
    path=directory/'host.json'
    path.write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    import winreg
    keypath='Software\\Google\\Chrome\\NativeMessagingHosts\\'+HOST
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,keypath,0,winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key,'',0,winreg.REG_SZ,str(path.resolve()))
    db.set_state('chrome.capture_extension',extension_id)
    return 'Chrome bridge connected. Enable capture for the same website in the extension popup.'


def validate_caller(caller):
    extension_id=db.get_state('chrome.capture_extension','')
    if not re.fullmatch('[a-p]{32}',extension_id) or caller.rstrip('/')!='chrome-extension://'+extension_id:
        raise ValueError('This Chrome extension is not connected to Anime Vault.')


def accept_message(message,caller):
    validate_caller(caller)
    if not isinstance(message,dict) or message.get('action')!='capture':
        raise ValueError('Unsupported browser message.')
    from app.core.download_discovery import sources
    allowed={origin(row['url']) for row in sources()}
    site=message.get('site')
    if not isinstance(site,str) or origin(site) not in allowed:
        raise ValueError('This website is not the selected download source in Anime Vault.')
    uri=message.get('magnet')
    validate(uri)
    return enqueue(uri)


def _read_exact(stream,length):
    chunks=[]
    while length:
        part=stream.read(length)
        if not part: raise ValueError('Incomplete native message.')
        chunks.append(part);length-=len(part)
    return b''.join(chunks)


def read_message(stream):
    length=struct.unpack('<I',_read_exact(stream,4))[0]
    if not 0<length<=65536: raise ValueError('Native message exceeds the size limit.')
    return json.loads(_read_exact(stream,length).decode('utf-8'))


def write_message(stream,value):
    encoded=json.dumps(value).encode('utf-8')
    stream.write(struct.pack('<I',len(encoded))+encoded);stream.flush()


def launch_desktop(desktop_executable=None):
    from app.instance_lock import profile_instance_lock
    if sys.platform!='win32':
        from PyQt5.QtCore import QCoreApplication
        app=QCoreApplication.instance() or QCoreApplication([])
    lock=profile_instance_lock(db.DATA_DIR)
    if not lock.tryLock(): return
    lock.unlock()
    if getattr(sys,'frozen',False):
        desktop=Path(desktop_executable or sys.executable)
        args=[str(desktop),'--from-browser']
        working_directory=desktop.parent
    else:
        pythonw=Path(sys.executable).with_name('pythonw.exe')
        args=[str(pythonw if pythonw.exists() else Path(sys.executable)),str(ROOT/'main.py'),'--from-browser']
        working_directory=ROOT
    env=None
    if desktop_executable is not None:
        # The GUI is a separate PyInstaller application with its own runtime.
        env={**os.environ,'PYINSTALLER_RESET_ENVIRONMENT':'1'}
    subprocess.Popen(args,cwd=str(working_directory),env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def run(args=None,stdin=None,stdout=None,*,desktop_executable=None):
    # A windowed executable has no Python console streams, even when Chrome
    # supplied native-messaging pipe handles. Reuse the native worker adapter.
    from builtin_torrent_host import binary_stream
    source = stdin if stdin is not None else binary_stream('stdin','rb',-10)
    target = stdout if stdout is not None else binary_stream('stdout','wb',-11)
    if sys.platform=='win32' and stdin is None:
        import msvcrt
        msvcrt.setmode(source.fileno(),os.O_BINARY)
        if stdout is None:msvcrt.setmode(target.fileno(),os.O_BINARY)
    try:
        caller=(sys.argv[1:] if args is None else args)[0]
        message=read_message(source)
        if isinstance(message,dict) and message.get('action')=='connect':
            validate_caller(caller)
            return connected_loop(message,caller,source,target)
        identifier=accept_message(message,caller)
        if desktop_executable is None:
            launch_desktop()
        else:
            launch_desktop(desktop_executable)
        write_message(target,{'ok':True,'id':identifier})
        return 0
    except Exception:
        # Do not echo magnet tracker URLs, local credentials or raw browser data.
        write_message(target,{'ok':False,'error':'Capture failed. Check the connected extension ID and selected source website in Anime Vault.'})
        return 1


def connected_loop(initial,caller,source,target):
    import queue,threading,time
    from app.core import source_bridge
    received=queue.Queue()
    def read():
        try:
            while True: received.put(read_message(source))
        except Exception: received.put(None)
    reader=threading.Thread(target=read,daemon=True);reader.start()
    message=initial;seen=0;site='';sites=[];enabled=False
    try:
        while True:
            validate_caller(caller)
            if message is not None:
                action=message.get('action')
                if action in ('connect','heartbeat'):
                    raw_sites = message.get('sites')
                    if isinstance(raw_sites, list):
                        sites = [origin(s) for s in raw_sites if s]
                        site = sites[0] if sites else ''
                    else:
                        site = origin(message.get('site', '')) if message.get('site') else ''
                        sites = [site] if site else []
                    enabled=message.get('enabled') is True
                elif action=='search_result':
                    try: source_bridge.finish(message.get('id'),sites or site,message.get('results'),message.get('error'))
                    except ValueError: pass  # A cancelled/expired search must not drop the bridge.
                message=None
            if time.monotonic()-seen>=4:
                source_bridge.heartbeat(sites or site,enabled);seen=time.monotonic()
                write_message(target,{'action':'connected','site':site,'sites':sites})
            if enabled:
                command=source_bridge.claim(sites or site)
                if command: write_message(target,{'action':'search','id':command['id'],'url':command['url']})
            try:
                message=received.get(timeout=.3)
                if message is None: return 0
            except queue.Empty: pass
    finally:
        source_bridge.heartbeat(sites or site,False,online=False)

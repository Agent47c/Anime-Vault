"""Session-owned HLS streams for the local mobile listener."""

import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app.core.mobile_transcode import transcode
from app.core.mobile_tracks import inspect

SEGMENT_NAME = re.compile(r'segment-(\d{6})\.ts')
SEGMENT_DURATION = re.compile(r'^#EXTINF:([0-9.]+),', re.MULTILINE)
SEGMENT_SECONDS = 4
STOP_GRACE = 60
SEEK_GRACE = 5
ACTIVE_LEASE = 180
PAUSED_LEASE = 1800


class Encoder:
    def __init__(self, stream):
        self.cancelled=threading.Event()
        self.result=None
        self.thread=threading.Thread(target=self._run,args=(stream,),name='AnimeVault-HLS-Encoder',daemon=True)
        self.thread.start()

    def _run(self,stream):
        try:
            transcode(stream.source,stream.playlist,self.cancelled,segments=SEGMENT_SECONDS,offset=stream.offset,
                      encoder=stream.encoder,audio_track=stream.audio_track)
        except Exception as error:
            if not self.cancelled.is_set():
                import logging
                logging.getLogger(__name__).info('HLS %s encoder failed: %s',stream.encoder,type(error).__name__)
            self.result=1
        else:
            self.result=0

    def poll(self):
        return self.result


@dataclass
class Stream:
    episode_id: int
    owner: dict
    source: Path
    directory: Path
    offset: float
    duration: float
    encoder: str
    deadline: float
    audio_track: int | None = None
    process: Encoder | None = None
    stopped: bool = False

    @property
    def playlist(self):
        return self.directory / 'index.m3u8'

    def has_segment(self):
        return self.playlist.is_file() and (self.directory / 'segment-000000.ts').is_file()


class HlsStreams:
    def __init__(self):
        self._lock=threading.Lock()
        self._closed=threading.Event()
        self._streams={}
        self._root=None
        self._thread=None
        self._amd=None

    @staticmethod
    def _terminate(stream):
        if stream.process:stream.process.cancelled.set()

    def start(self, episode_id, owner, source, position, previous=None, audio_track=None):
        duration,tracks=inspect(source)
        if audio_track is not None and not any(track['id']==audio_track for track in tracks['audio']):
            raise ValueError('That audio track is unavailable for this episode.')
        offset=min(position,max(0,duration-1)) if duration>0 else 0
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError('The streaming server is shutting down.')
            old = self._checked(previous,owner) if previous else None
            if old and old.episode_id!=episode_id:raise KeyError(previous)
            if sum(not stream.stopped and stream is not old for stream in self._streams.values())>=2 or len(self._streams)>=8:
                raise RuntimeError('The PC is serving other episodes. Try again shortly.')
            if self._root is None:
                self._root=tempfile.TemporaryDirectory(prefix='anime-vault-hls-',ignore_cleanup_errors=True)
            key=secrets.token_hex(16)
            directory=Path(self._root.name)/key
            directory.mkdir()
            encoder='amd' if os.name=='nt' and self._amd is not False else 'cpu'
            stream=Stream(episode_id,owner,source,directory,offset,duration,encoder,time.monotonic()+ACTIVE_LEASE,audio_track)
            try:stream.process=Encoder(stream)
            except RuntimeError:
                shutil.rmtree(directory,ignore_errors=True)
                raise
            self._streams[key]=stream
            if old and not old.stopped:
                old.stopped=True
                old.deadline=time.monotonic()+SEEK_GRACE
                self._terminate(old)
            if self._thread is None:
                self._thread=threading.Thread(target=self._reap,name='AnimeVault-HLS',daemon=True)
                self._thread.start()
            return key

    def _checked(self,key,owner):
        stream=self._streams.get(key)
        if not stream or stream.owner is not owner:
            raise KeyError(key)
        return stream

    def get(self,key,owner,paused=None):
        with self._lock:
            stream=self._checked(key,owner)
            if stream.stopped:
                raise KeyError(key)
            if paused is not None:
                stream.deadline=time.monotonic()+(PAUSED_LEASE if paused else ACTIVE_LEASE)
            return stream

    def stop(self,key,owner):
        with self._lock:
            stream=self._checked(key,owner)
            if not stream.stopped:
                stream.stopped=True
                stream.deadline=time.monotonic()+STOP_GRACE
                self._terminate(stream)

    def _reap(self):
        while not self._closed.wait(1):
            now=time.monotonic()
            with self._lock:
                for key,stream in tuple(self._streams.items()):
                    if now>=stream.deadline:
                        self._terminate(stream)
                        if stream.process and stream.process.poll() is None:continue
                        shutil.rmtree(stream.directory,ignore_errors=True)
                        if not stream.directory.exists():del self._streams[key]
                        continue
                    if stream.stopped or stream.encoder!='amd':continue
                    if stream.has_segment():self._amd=True
                    elif stream.process.poll() not in (None,0):
                        stream.encoder='cpu'
                        self._amd=False
                        try:stream.process=Encoder(stream)
                        except RuntimeError:stream.process=None

    def close(self):
        self._closed.set()
        with self._lock:
            for stream in self._streams.values():self._terminate(stream)
            for stream in self._streams.values():
                if stream.process:stream.process.thread.join(timeout=1)
            if self._root:self._root.cleanup()

    @staticmethod
    def state(stream):
        result=stream.process.poll() if stream.process else -1
        if stream.has_segment():
            return 'failed' if result not in (None,0) else 'ready'
        if stream.encoder=='amd' and result not in (None,0):return 'preparing'
        return 'preparing' if result is None else 'failed'

    @staticmethod
    def available_until(stream):
        try:manifest=stream.playlist.read_text(encoding='utf-8')
        except OSError:return stream.offset
        return min(stream.duration or float('inf'),stream.offset+sum(float(value) for value in SEGMENT_DURATION.findall(manifest)))

    @staticmethod
    def playlist_text(stream):
        lines=stream.playlist.read_text(encoding='utf-8').splitlines()
        # Start at the beginning of the EVENT timeline, even if the PC has
        # already encoded multiple segments when the phone opens the playlist.
        lines.insert(1,'#EXT-X-START:TIME-OFFSET=0,PRECISE=YES')
        return '\n'.join('segment/'+match[1] if (match:=SEGMENT_NAME.fullmatch(line)) else line for line in lines)+'\n'

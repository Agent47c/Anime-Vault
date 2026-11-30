"""Prepare private, complete files for the mobile companion independently of HLS."""

import hashlib
import html
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.core.mobile_tracks import inspect, select_audio, subtitle_cues
from app.core.mobile_transcode import transcode

RETENTION = 24 * 60 * 60
MAX_JOBS = 8
CHUNK = 1024 * 1024


def source_version(path):
    stat = path.stat()
    return hashlib.sha256(f'{path}\0{stat.st_size}\0{stat.st_mtime_ns}'.encode()).hexdigest()


def _direct_mp4(source):
    import av

    if source.suffix.lower() != '.mp4':
        return False
    with source.open('rb') as file, av.open(file, options={'protocol_whitelist': 'file'}) as media:
        video = list(media.streams.video)
        audio = list(media.streams.audio)
        return (len(video) == 1 and video[0].codec_context.name == 'h264'
                and video[0].codec_context.format is not None and video[0].codec_context.format.name == 'yuv420p'
                and video[0].width <= 1280 and video[0].height <= 720
                and len(audio) <= 1 and all(track.codec_context.name == 'aac' for track in audio))


def _timestamp(seconds):
    millis = max(0,round(seconds * 1000))
    minutes, remainder = divmod(millis,60000)
    hours, minutes = divmod(minutes,60)
    seconds, millis = divmod(remainder,1000)
    return f'{hours:02}:{minutes:02}:{seconds:02}.{millis:03}'


def _write_subtitles(source, track, target):
    with target.open('w',encoding='utf-8') as output:
        output.write('WEBVTT\n\n')
        for cue in subtitle_cues(source,track):
            caption = '\n'.join(line for line in cue['text'].splitlines() if line.strip())
            output.write(f"{_timestamp(cue['start'])} --> {_timestamp(cue['end'])}\n{html.escape(caption,quote=False)}\n\n")


@dataclass
class OfflineJob:
    id: str
    owner: dict
    episode_id: int
    source: Path
    version: str
    directory: Path
    state: str = 'queued'
    progress: float = 0
    deadline: float = field(default_factory=lambda: time.monotonic() + RETENTION)
    manifest: dict = field(default_factory=dict)

    @property
    def video(self):
        return self.directory / 'video.mp4'


class OfflineJobs:
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}
        self._root = None
        self._worker = None
        self._closed = threading.Event()

    def _prune(self):
        for key, job in tuple(self._jobs.items()):
            if job.state in ('ready','failed') and job.deadline <= time.monotonic():
                shutil.rmtree(job.directory,ignore_errors=True)
                if not job.directory.exists():
                    del self._jobs[key]

    def _maintain(self):
        while not self._closed.wait(30):
            with self._lock:
                self._prune()

    def prepare(self,owner,episode_id,source):
        version = source_version(source)
        with self._lock:
            self._prune()
            for job in self._jobs.values():
                if (job.owner is owner and job.episode_id == episode_id and job.version == version
                    and job.state != 'failed'):
                    return job
            if self._closed.is_set() or len(self._jobs) >= MAX_JOBS:
                raise RuntimeError('Offline preparation is busy. Try again shortly.')
            if self._root is None:
                self._root = tempfile.TemporaryDirectory(prefix='anime-vault-offline-',ignore_cleanup_errors=True)
                threading.Thread(target=self._maintain,name='AnimeVault-Offline-Cleanup',daemon=True).start()
            key = secrets.token_hex(16)
            directory = Path(self._root.name) / key
            directory.mkdir()
            job = OfflineJob(key,owner,episode_id,source,version,directory)
            self._jobs[key] = job
            if self._worker is None:
                self._worker = threading.Thread(target=self._run,name='AnimeVault-Offline-Encoder',daemon=True)
                self._worker.start()
            return job

    def get(self,key,owner):
        with self._lock:
            self._prune()
            job = self._jobs.get(key)
            if job is None or job.owner is not owner:
                raise KeyError(key)
            return job

    def finish(self,job):
        with self._lock:
            job.deadline = min(job.deadline,time.monotonic() + 60)

    def _run(self):
        try:
            while not self._closed.is_set():
                with self._lock:
                    job = next((j for j in self._jobs.values() if j.state == 'queued'),None)
                    if job is None:
                        self._worker = None
                        return
                    job.state = 'preparing'
                try:
                    job.manifest = self._encode(job)
                    job.progress = 1
                    job.state = 'ready'
                except Exception:
                    if not self._closed.is_set():
                        logging.getLogger(__name__).warning('Offline preparation failed',exc_info=True)
                    shutil.rmtree(job.directory,ignore_errors=True)
                    job.state = 'failed'
                    job.deadline = time.monotonic() + 60
        finally:
            if self._closed.is_set() and self._root:
                self._root.cleanup()

    def _encode(self,job):
        import av

        duration, tracks = inspect(job.source)
        if not duration:
            raise ValueError('No playable episode duration.')
        if _direct_mp4(job.source):
            copied = 0
            length = job.source.stat().st_size
            with job.source.open('rb') as source, job.video.open('wb') as output:
                while data := source.read(CHUNK):
                    if self._closed.is_set():
                        raise InterruptedError
                    output.write(data)
                    copied += len(data)
                    job.progress = min(.95,copied / length * .95)
        else:
            def update(position):
                job.progress = min(.95,position / duration * .95)
            if os.name == 'nt':
                try:
                    transcode(job.source,job.video,self._closed,encoder='amd',on_progress=update)
                except InterruptedError:
                    raise
                except Exception:
                    job.video.unlink(missing_ok=True)
                    transcode(job.source,job.video,self._closed,on_progress=update)
            else:
                transcode(job.source,job.video,self._closed,on_progress=update)
        with job.source.open('rb') as raw, av.open(raw,options={'protocol_whitelist':'file'}) as media:
            audio = select_audio(media)
            tracks['audio'] = [track for track in tracks['audio'] if audio is not None and track['id'] == audio.index]
        for track in tracks['subtitles']:
            if self._closed.is_set():
                raise InterruptedError
            _write_subtitles(job.source,track['id'],job.directory / f"{track['id']}.vtt")
        if source_version(job.source) != job.version:
            raise OSError('The original episode changed during preparation.')
        with job.video.open('rb') as file:
            digest = hashlib.file_digest(file,'sha256').hexdigest()
        return dict(duration=duration,tracks=tracks,size=job.video.stat().st_size,sha256=digest,version=job.version)

    def close(self):
        self._closed.set()
        with self._lock:
            if self._root and not self._worker:
                self._root.cleanup()

"""Temporary, seekable copies for phones that cannot decode a library video."""

import logging
import tempfile
import threading
from fractions import Fraction
from pathlib import Path
from app.core.mobile_tracks import select_audio


def transcode(source, target, cancelled, *, segments=None, offset=0, encoder='cpu', audio_track=None,
              on_progress=None):
    import av

    with source.open('rb') as input_file, av.open(input_file, options={'protocol_whitelist': 'file'}) as original:
        video = next((stream for stream in original.streams.video
                      if not stream.disposition & av.stream.Disposition.attached_pic), None)
        if video is None:
            raise ValueError('The episode has no video track.')
        audio = select_audio(original, audio_track)
        media_origin = Fraction(original.start_time or 0, av.time_base)
        origin = media_origin + Fraction(offset).limit_denominator(1000)
        if offset:
            original.seek(round(origin * av.time_base), backward=True)
        source_rate = video.average_rate or Fraction(24)
        rate = min(source_rate, Fraction(30))
        video_base = Fraction(1, 90000)
        frame_interval = round(1 / (rate * video_base))
        last_video_pts = -1
        video.thread_count = 2
        reformat = av.video.reformatter.VideoReformatter()
        hls = segments is not None
        options = {'hls_time':str(segments),'hls_playlist_type':'event','hls_flags':'independent_segments+temp_file',
                   'hls_segment_filename':str(target.with_name('segment-%06d.ts'))} if hls else {'movflags':'+faststart'}
        next_keyframe = 0
        factor = min(1, 1280 / video.width, 720 / video.height)

        with av.open(str(target), 'w', format='hls' if hls else 'mp4', options=options) as output:
            picture = output.add_stream('h264_amf' if encoder=='amd' else 'libx264', rate=rate)
            picture.width = max(2, int(video.width * factor) // 2 * 2)
            picture.height = max(2, int(video.height * factor) // 2 * 2)
            picture.pix_fmt = 'nv12' if encoder=='amd' else 'yuv420p'
            picture.options = {'preset': 'veryfast', 'profile': 'baseline', 'level': '3.1', 'crf': '22',
                               'maxrate': '3000k', 'bufsize': '6000k', 'threads': '2'}
            if hls and encoder=='cpu':picture.options={**picture.options,'sc_threshold':'0','forced-idr':'1'}
            if encoder=='amd':
                picture.options={'quality':'speed','profile':'constrained_baseline','forced_idr':'true','rc':'cbr'}
                picture.bit_rate=2400000
            if hls:picture.gop_size=max(1,round(rate*segments))
            picture.codec_context.time_base = video_base
            sound = output.add_stream('aac', rate=48000) if audio else None
            if sound:
                sound.layout = 'stereo'
                sound.bit_rate = 128000
                resample = av.AudioResampler(format='fltp', layout='stereo', rate=48000)

            def encode(stream, frame=None):
                for packet in stream.encode(frame):
                    output.mux(packet)

            for packet in original.demux(*([video, audio] if audio else [video])):
                if cancelled.is_set():
                    raise InterruptedError
                for frame in packet.decode():
                    if packet.stream.index == video.index:
                        position = max(0, last_video_pts + frame_interval) if frame.pts is None else round((frame.pts * frame.time_base - origin) / video_base)
                        if position <= last_video_pts or (source_rate > rate and position // frame_interval == last_video_pts // frame_interval):
                            continue
                        frame = reformat.reformat(frame, picture.width, picture.height, picture.pix_fmt)
                        frame.pts, frame.time_base = position, video_base
                        if hls:
                            frame.pict_type = av.video.frame.PictureType.NONE
                            if position>=next_keyframe:
                                frame.pict_type=av.video.frame.PictureType.I
                                next_keyframe += round(segments/video_base)
                        encode(picture, frame)
                        last_video_pts = position
                        if on_progress:
                            on_progress(float(position * video_base))
                    elif not offset or frame.pts is None or frame.pts*frame.time_base>=origin:
                        for converted in resample.resample(frame):
                            if converted.pts is not None:
                                converted.pts -= round(origin / converted.time_base)
                            encode(sound, converted)
            if last_video_pts < 0:
                raise ValueError('The episode has no decodable video frames.')
            encode(picture)
            if sound:
                for converted in resample.resample(None):
                    if converted.pts is not None:
                        converted.pts -= round(origin / converted.time_base)
                    encode(sound, converted)
                encode(sound)


class CompatibleStreams:
    """Keep a small cache for this listener and run one encoder at a time."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._jobs = {}
        self._directory = None
        self._worker = None

    @staticmethod
    def _key(source, audio_track):
        stat = source.stat()
        return source, stat.st_size, stat.st_mtime_ns, audio_track

    def prepare(self, source, audio_track=None):
        key = self._key(source, audio_track)
        with self._lock:
            previous = self._jobs.get(key)
            if previous and previous['state'] != 'failed':
                return previous['state']
            if self._cancelled.is_set() or (self._worker and self._worker.is_alive()):
                return 'busy'
            if self._directory is None:
                self._directory = tempfile.TemporaryDirectory(prefix='anime-vault-mobile-', ignore_cleanup_errors=True)
            if previous:
                del self._jobs[key]
            while len(self._jobs) >= 4:
                oldest = next(iter(self._jobs))
                self._jobs[oldest]['path'].unlink(missing_ok=True)
                del self._jobs[oldest]
            with tempfile.NamedTemporaryFile(dir=self._directory.name, suffix='.mp4', delete=False) as file:
                job = {'state': 'preparing', 'path': Path(file.name)}
            self._jobs[key] = job
            self._worker = threading.Thread(target=self._prepare, args=(key, job), name='AnimeVault-Mobile-Encoder', daemon=True)
            self._worker.start()
            return 'preparing'

    def _prepare(self, key, job):
        try:
            transcode(key[0], job['path'], self._cancelled, audio_track=key[-1])
            if self._key(key[0], key[-1]) != key:
                raise OSError('The source episode changed during preparation.')
            state = 'ready'
        except Exception as error:
            if not isinstance(error, InterruptedError):
                logging.getLogger(__name__).warning('Mobile compatibility encoding failed', exc_info=True)
            state = 'failed'
            job['path'].unlink(missing_ok=True)
        with self._lock:
            job['state'] = state
            if self._cancelled.is_set():
                self._directory.cleanup()

    def lookup(self, source, audio_track=None):
        key = self._key(source, audio_track)
        with self._lock:
            job = self._jobs.pop(key, None)
            if job:
                self._jobs[key] = job
                return job['state'], job['path'] if job['state'] == 'ready' else None
        return 'missing', None

    def close(self):
        self._cancelled.set()
        with self._lock:
            if self._directory and not (self._worker and self._worker.is_alive()):
                self._directory.cleanup()

"""Discover local audio tracks and extract timed text for mobile playback."""

import html
import re


TEXT_SUBTITLES = frozenset({'ass', 'ssa', 'subrip', 'srt', 'webvtt', 'mov_text', 'text'})
ASS_TAGS = re.compile(r'\{\\[^}]*\}')
DRAWING = re.compile(r'\{[^}]*\\p[1-9]\d*[^}]*\}')
HTML_TAGS = re.compile(r'</?(?:i|b|u|s|font|c|ruby|rt|v|lang)(?:[ .][^>]*)?>', re.I)


def track_info(media):
    def describe(stream):
        return {
            'id': stream.index,
            'language': stream.metadata.get('language', 'und'),
            'title': stream.metadata.get('title', ''),
            'default': bool(stream.disposition & stream.disposition.default),
            'forced': bool(stream.disposition & stream.disposition.forced),
        }

    return {
        'audio': [describe(stream) for stream in media.streams.audio],
        'subtitles': [describe(stream) for stream in media.streams.subtitles
                      if stream.codec_context.name in TEXT_SUBTITLES],
    }


def inspect(source):
    import av

    try:
        with source.open('rb') as handle, av.open(handle, options={'protocol_whitelist': 'file'}) as media:
            return media.duration / av.time_base if media.duration else 0, track_info(media)
    except (OSError, ValueError):
        return 0, {'audio': [], 'subtitles': []}


def select_audio(media, track_id=None):
    if track_id is None:
        return next((stream for stream in media.streams.audio if stream.disposition & stream.disposition.default),
                    next(iter(media.streams.audio), None))
    for stream in media.streams.audio:
        if stream.index == track_id:
            return stream
    raise ValueError('That audio track is unavailable for this episode.')


def subtitle_cues(source, track_id):
    import av

    with source.open('rb') as handle, av.open(handle, options={'protocol_whitelist': 'file'}) as media:
        stream = next((item for item in media.streams.subtitles
                       if item.index == track_id and item.codec_context.name in TEXT_SUBTITLES), None)
        if stream is None:
            raise ValueError('That subtitle track is unavailable for this episode.')
        origin = (media.start_time or 0) / av.time_base
        cues = []
        for packet in media.demux(stream):
            if packet.pts is None:
                continue
            start = float(packet.pts * packet.time_base) - origin
            duration = float(packet.duration * packet.time_base) if packet.duration else 0
            for subtitle in packet.decode():
                rectangles = getattr(subtitle, 'rects', (subtitle,))
                start_offset = getattr(subtitle, 'start_display_time', 0) / 1000
                end_offset = getattr(subtitle, 'end_display_time', 0) / 1000
                end = start + (duration or (end_offset if 0 < end_offset < 600 else 3))
                for rectangle in rectangles:
                    raw = getattr(rectangle, 'text', b'')
                    ass = getattr(rectangle, 'ass', b'')
                    # Decode the UTF-8 bytes directly. PyAV 16's dialogue
                    # accessor can raise on Unicode punctuation in ASS.
                    if not raw and ass:
                        fields = ass.split(b',', 9 if ass.startswith(b'Dialogue:') else 8)
                        raw = fields[-1]
                    text = raw.decode('utf-8', errors='replace')
                    if DRAWING.search(text):
                        continue
                    text = ASS_TAGS.sub('', text).replace(r'\N', '\n').replace(r'\n', '\n').replace(r'\h', ' ')
                    text = html.unescape(HTML_TAGS.sub('', text)).strip()
                    if text and end > max(0, start + start_offset):
                        cues.append({'start': max(0, start + start_offset), 'end': end, 'text': text})
        return sorted(cues, key=lambda cue: cue['start'])

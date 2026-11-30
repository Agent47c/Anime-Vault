import http.client
import hashlib
import io
import json
import socket
import ssl
import struct
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, time as day_time
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import db
from app.api import mobile
from app.core import adult_content, identity, mobile_connection, playback
import test_home_screen
import test_ui_regressions


class MobileAPI(unittest.TestCase):
    setUp = test_ui_regressions.Regressions.setUp
    tearDown = test_ui_regressions.Regressions.tearDown

    @classmethod
    def setUpClass(cls):
        test_ui_regressions.Regressions.setUpClass.__func__(cls)

    def test_offline_file_is_private_versioned_resumable_and_keeps_original(self):
        import av
        from fractions import Fraction

        path, ids = test_home_screen.HomeTests.episode(self)
        with av.open(str(path),'w',format='matroska') as fixture:
            video = fixture.add_stream('mpeg4',rate=8)
            video.width,video.height,video.pix_fmt=64,48,'yuv420p'
            subtitle = fixture.add_stream('ass')
            subtitle.metadata['language']='eng'
            subtitle.time_base=Fraction(1,1000)
            for index in range(18):
                frame=av.VideoFrame(64,48,'yuv420p')
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                frame.pts,frame.time_base=index,Fraction(1,8)
                for packet in video.encode(frame):
                    fixture.mux(packet)
            cue=av.Packet(b'0,0,Default,,0,0,0,,Offline subtitle')
            cue.stream=subtitle
            cue.time_base=Fraction(1,1000)
            cue.pts=cue.dts=200
            cue.duration=1000
            fixture.mux(cue)
            for packet in video.encode():
                fixture.mux(packet)
        original = path.read_bytes()
        code='AV48PF12'
        with TestClient(mobile.create_api(code),base_url='https://testserver',client=('192.168.0.23',50000)) as client:
            bearer=lambda: {'Authorization':'Bearer '+client.post('/pair',json={'code':code}).json()['token']}
            owner,other=bearer(),bearer()
            prepared=client.post('/offline/prepare',json={'episode_id':ids[0]},headers=owner)
            self.assertEqual(prepared.status_code,200,prepared.text)
            job=prepared.json()['id']
            status=f'/offline/status/{job}'
            self.assertEqual(client.get(status,headers=other).status_code,404)
            for _ in range(150):
                state=client.get(status,headers=owner).json()['state']
                if state in ('ready','failed'):
                    break
                time.sleep(.04)
            self.assertEqual(state,'ready')
            manifest=client.get(f'/offline/manifest/{ids[0]}',params={'job_id':job},headers=owner).json()
            video_url=f'/offline/file/{job}'
            transfer={'sha256':manifest['sha256']}
            self.assertEqual(client.get(video_url,params={'sha256':'0'*64},headers=owner).status_code,412)
            full=client.get(video_url,params=transfer,headers=owner)
            tail=client.get(video_url,params=transfer,headers={**owner,'Range':'bytes=32-'})
            self.assertEqual(tail.status_code,206)
            self.assertEqual(tail.content,full.content[32:])
            self.assertEqual(len(full.content),manifest['size'])
            self.assertEqual(hashlib.sha256(full.content).hexdigest(),manifest['sha256'])
            sub_id=manifest['tracks']['subtitles'][0]['id']
            self.assertIn('Offline subtitle',client.get(f'/offline/subtitle/{job}/{sub_id}',headers=owner).text)
            self.assertEqual(client.post(f'/offline/complete/{job}',headers=owner).status_code,200)
        self.assertEqual(path.read_bytes(),original)

    def test_offline_progress_cannot_replace_newer_progress(self):
        _, ids=test_home_screen.HomeTests.episode(self)
        episode_id=ids[0]
        client,_=self.client()
        base=time.time_ns()//1_000_000-5000

        def sync(position,ts):
            result=client.post('/playback/progress/batch',json={'checkpoints':[
                {'episode_id':episode_id,'position':position,'duration':40,'ts':ts},
            ]})
            self.assertEqual(result.status_code,200)
            return result.json()['results'][0]

        self.assertEqual(sync(15,base),'saved')
        self.assertEqual(sync(2,base-1),'stale')
        self.assertEqual(client.get('/resume').json()['position'],15)
        self.assertEqual(sync(5,base+1),'saved')  # A deliberate rewind on a newer checkpoint.
        self.assertEqual(client.get('/resume').json()['position'],5)
        self.assertEqual(sync(30,base+90000),'future_timestamp')

    def client(self, on_imported=None):
        code = 'AV48PF12'
        api = mobile.create_api(code, on_imported)
        client = TestClient(api, base_url='https://testserver', client=('192.168.0.23', 50000))
        self.assertEqual(client.get('http://testserver/library').status_code, 400)
        with TestClient(api, base_url='https://testserver', client=('203.0.113.23', 50000)) as public:
            self.assertEqual(public.get('/library', headers={'X-Forwarded-For': '192.168.0.23'}).status_code, 403)
        self.assertEqual(client.get('/library').status_code, 401)
        response = client.post('/pair', json={'code': code})
        self.assertEqual(response.status_code, 200)
        client.headers['Authorization'] = 'Bearer ' + response.json()['token']
        return client, code

    def test_pairing_codes_accept_lowercase_and_limit_failed_guesses(self):
        code = mobile_connection.new_code()
        self.assertRegex(code, r'^(?=.*[A-Z])(?=.*[0-9])[A-Z0-9]{8}$')
        client = TestClient(mobile.create_api(code), base_url='https://testserver', client=('192.168.0.23', 50000))
        self.assertEqual(client.post('/pair', json={'code': code.lower()}).status_code, 200)
        wrong = 'TTTT1111' if code != 'TTTT1111' else 'NNNN1111'
        for _ in range(5):
            self.assertEqual(client.post('/pair', json={'code': wrong}).status_code, 401)
        self.assertEqual(client.post('/pair', json={'code': code}).status_code, 429)

    def test_adult_access_is_specific_to_the_paired_phone(self):
        adult_id = db.upsert_franchise(dict(anilist_id=99, display_title='Restricted', is_adult=1))
        adult_content.set_password('passphrase')
        client, code = self.client()
        other = client.post('/pair', json={'code': code}).json()['token']
        self.assertEqual(client.get(f'/library/{adult_id}').status_code, 404)
        self.assertEqual(client.post('/adult/unlock', json={'password': 'passphrase'}).status_code, 200)
        self.assertEqual(client.get(f'/library/{adult_id}').status_code, 200)
        self.assertEqual(client.get(f'/library/{adult_id}', headers={'Authorization': 'Bearer ' + other}).status_code, 404)
        self.assertEqual(client.post('/adult/lock').status_code, 200)
        self.assertEqual(client.get(f'/library/{adult_id}').status_code, 404)

    def test_mobile_library_filters_and_calendar_use_phone_visibility(self):
        today = datetime.now().date()
        stamp = int(datetime.combine(today, day_time(12)).timestamp())
        for identifier, title, adult in [(930, 'Alpha Calendar fixture', False), (931, 'Zulu Calendar fixture', False), (932, 'Restricted Calendar fixture', True)]:
            db.upsert_franchise(dict(anilist_id=identifier, display_title=title, is_adult=int(adult),
                watch_status='WATCHED', metadata_json=json.dumps({'nextAiringEpisode': {'episode': 8, 'airingAt': stamp}})))
        adult_content.set_password('passphrase')
        client, _ = self.client()
        rows = client.get('/library', params={'search':'Calendar fixture','watch_status':'WATCHED','sort_order':'DESC'}).json()
        self.assertEqual([item['title'] for item in rows], ['Zulu Calendar fixture','Alpha Calendar fixture'])
        titles = lambda result: [entry['title'] for entry in result['entries'] if entry['title'].endswith('Calendar fixture')]
        calendar = client.get('/calendar').json()
        self.assertEqual(len(calendar['days']), 7)
        self.assertIn(today.isoformat(), calendar['days'])
        self.assertEqual(titles(calendar), ['Alpha Calendar fixture','Zulu Calendar fixture'])
        self.assertEqual(client.post('/adult/unlock', json={'password':'passphrase'}).status_code, 200)
        self.assertEqual(titles(client.get('/calendar').json()), ['Alpha Calendar fixture','Restricted Calendar fixture','Zulu Calendar fixture'])

    def test_mobile_discovery_forwards_dates_and_downloads_include_live_progress(self):
        client, _ = self.client()
        today = datetime.now().date()
        release = {'id': 123, 'title': {'english':'Example'}, 'format':'TV', 'startDate':{'year':today.year}}
        with patch.object(mobile.release_news, 'discover', return_value=([release], True)) as discover:
            result = client.get('/discover', params={'start':today.isoformat(),'end':today.isoformat(),
                'sort':'TITLE_ENGLISH','genre':'Action','media_format':'TV'}).json()
            self.assertTrue(result['more'])
            self.assertEqual(result['results'][0]['format'], 'TV')
            self.assertEqual(discover.call_args.kwargs['date_range'], (today,today))
            self.assertEqual(discover.call_args.kwargs['sort'], 'TITLE_ENGLISH')
        self.assertEqual(client.get('/discover',params={'start':today.isoformat()}).status_code,422)
        with patch.object(mobile.downloads,'jobs',return_value=[dict(id='job',title='Example',status='Downloading',
                downloaded=320,total=800,progress=.4,download_rate=512)]):
            row = client.get('/downloads').json()[0]
            self.assertEqual((row['status'],row['progress'],row['downloaded'],row['total'],row['download_rate']),
                             ('Downloading',.4,320,800,512))

    def test_download_series_details_expose_both_title_variants(self):
        fid = db.upsert_franchise(dict(anilist_id=985, display_title='Spirited Away',
                                       title_en='Spirited Away', title_romaji='Sen to Chihiro no Kamikakushi'))
        client, _ = self.client()
        series = client.get(f'/library/{fid}').json()
        self.assertEqual(series['english_title'], 'Spirited Away')
        self.assertEqual(series['romaji_title'], 'Sen to Chihiro no Kamikakushi')

    def test_desktop_settings_can_enable_and_rotate_a_real_https_listener(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        cert, key, ca = mobile_connection.create_certificate('127.0.0.1')
        settings = mobile_connection.MobileSettings(True, '127.0.0.1', port, pairing_code=mobile_connection.new_code(),
                                                    certificate=cert, private_key=key, ca_certificate=ca)
        context = ssl.create_default_context(cadata=Path(ca).read_bytes())
        listener = mobile.MobileListener(None)
        self.addCleanup(listener.close)

        def request(code):
            for _ in range(20):
                connection = http.client.HTTPSConnection(settings.host, port, context=context, timeout=0.5)
                try:
                    connection.request('POST', '/pair', json.dumps({'code': code}), {'Content-Type': 'application/json'})
                    response = connection.getresponse()
                    response.read()
                    return response.status
                except (ConnectionRefusedError, TimeoutError):
                    time.sleep(0.05)
                finally:
                    connection.close()
            self.fail('Mobile HTTPS listener did not start')

        listener.configure(settings, persist=True)
        self.assertEqual(request(settings.pairing_code), 200)
        # An Android client can reset TCP after the TLS handshake without
        # completing an HTTP request. A fresh client must still be able to pair.
        with self.assertNoLogs('asyncio', level='ERROR'):
            with context.wrap_socket(socket.create_connection((settings.host, port), timeout=2),
                                     server_hostname=settings.host) as interrupted:
                linger = struct.pack('HH' if sys.platform == 'win32' else 'ii', 1, 0)
                interrupted.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.assertEqual(request(settings.pairing_code), 200)
        self.assertEqual(mobile_connection.load_settings(), settings)
        updated = replace(settings, pairing_code=mobile_connection.new_code())
        listener.configure(updated, persist=True)
        self.assertEqual(request(settings.pairing_code), 401)
        self.assertEqual(request(updated.pairing_code), 200)
        listener.configure(replace(updated, enabled=False), persist=True)
        self.assertFalse(mobile_connection.load_settings().enabled)

    def test_mobile_settings_reject_a_ca_from_a_different_certificate(self):
        cert, key, _ = mobile_connection.create_certificate('192.168.0.100')
        _, _, stale_ca = mobile_connection.create_certificate('192.168.0.100')
        settings = mobile_connection.MobileSettings(True, '192.168.0.100', pairing_code=mobile_connection.new_code(),
                                                    certificate=cert, private_key=key, ca_certificate=stale_ca)
        with self.assertRaisesRegex(ValueError, 'phone CA does not match'):
            settings.validate()

    def test_qr_contains_the_active_endpoint_code_and_public_fingerprint(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        cert, key, ca = mobile_connection.create_certificate('192.168.0.100')
        settings = mobile_connection.MobileSettings(True, '192.168.0.100', 8766, pairing_code='AV48PF12',
                                                    certificate=cert, private_key=key, ca_certificate=ca)
        payload = json.loads(mobile_connection.pairing_payload(settings))
        leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
        self.assertEqual(payload, {'app':'anime-vault','v':1,'host':'192.168.0.100','port':8766,
                                   'code':'AV48PF12','sha256':leaf.fingerprint(hashes.SHA256()).hex()})

    def test_stream_ranges_and_late_progress(self):
        path, ids = test_home_screen.HomeTests.episode(self)
        self.assertTrue(ids)
        client, _ = self.client()
        episode = ids[0]
        details = client.get(f'/library/{self.fid}').json()
        self.assertNotIn(str(path.parent), str(details))
        video = client.get(details['episodes'][0]['playback_url'], headers={'Range': 'bytes=0-6'})
        self.assertEqual(video.status_code, 206)
        self.assertEqual(video.content, b'example')
        route = f'/playback/{episode}'
        session = client.post(f'{route}/start').json()['session']
        data = dict(session=session, sequence=2, position=27, duration=120)
        revision = playback.revision()
        self.assertEqual(client.put(route, json=data).status_code, 200)
        self.assertEqual(client.put(route, json={**data, 'sequence': 1}).status_code, 409)
        self.assertEqual(playback.revision(), revision + 1)
        desktop_session = playback.claim_progress(ids)
        self.assertEqual(client.put(route, json={**data, 'sequence': 3}).status_code, 409)
        self.assertTrue(playback.save_progress(ids, 40, 120, session=desktop_session, sequence=1))
        self.assertEqual(client.get('/resume').json()['position'], 40)

    def test_resume_uses_the_saved_episode_and_the_confirmed_number(self):
        _, ids = test_home_screen.HomeTests.episode(self)
        episode_id = ids[0]
        with closing(db.get_connection()) as conn, conn:
            conn.execute('UPDATE episodes SET original_number=8,release_number=1,mapping_verified=0 WHERE id=?',
                         (episode_id,))
        self.assertTrue(playback.save_progress(ids, 40, 120))
        client, _ = self.client()
        resume = client.get('/resume').json()
        details = client.get(f'/library/{self.fid}').json()
        self.assertEqual((resume['episode_id'], resume['season'], resume['number']), (episode_id, 1, 8))
        self.assertEqual(details['episodes'][0]['number'], 8)
        with closing(db.get_connection()) as conn, conn:
            conn.execute('UPDATE episodes SET release_number=3,mapping_verified=1 WHERE id=?', (episode_id,))
        self.assertEqual(client.get('/resume').json()['number'], 3)
        self.assertEqual(client.get(f'/library/{self.fid}').json()['episodes'][0]['number'], 3)

    def test_resume_repairs_split_desktop_and_mobile_playback_pointers(self):
        first_path, first_ids = test_home_screen.HomeTests.episode(self)
        second_folder = first_path.parent.parent / 'Season 02'
        second_folder.mkdir()
        second_path = second_folder / 'Example S02E08.mkv'
        second_path.write_bytes(b'episode eight')
        season = db.upsert_season(dict(franchise_id=self.fid, season_number=2, title_display='Example S2',
                                       season_folder_path=str(second_folder), storage_state='ON_DISK',
                                       video_files_json=json.dumps([second_path.name])))
        identity.sync_inventory(season)
        identity.track_play(str(second_path))
        second_ids = playback.episode_ids(second_path)
        desktop_file_id = db.get_state('last_file_id')
        playback.save_progress(second_ids, 681, 1430)
        db.set_state('last_episode_id', str(first_ids[0]))
        playback.save_progress(first_ids, 65, 1430)

        client, _ = self.client()
        response = client.get('/resume')
        self.assertIn('no-store', response.headers['Cache-Control'])
        resumed = response.json()
        self.assertEqual((resumed['episode_id'], resumed['season'], resumed['number'], resumed['position']),
                         (second_ids[0], 2, 8, 681))
        self.assertEqual(client.get(f"/streams/{resumed['episode_id']}").content, b'episode eight')
        self.assertEqual(resumed['episode'], dict(id=second_ids[0], season=2, number=8,
                                                 playback_url=f'/streams/{second_ids[0]}',
                                                 progress=dict(position=681, duration=1430)))
        first = f'/playback/{first_ids[0]}'
        session = client.post(f'{first}/start').json()['session']
        self.assertEqual(client.put(first,json=dict(session=session,sequence=1,position=90,duration=1430)).status_code,200)
        self.assertNotEqual(db.get_state('last_file_id'), desktop_file_id)
        self.assertEqual(Path(identity.last_path()), first_path)
        self.assertEqual(client.get('/resume').json()['episode_id'], first_ids[0])
        identity.track_play(str(second_path))
        self.assertEqual(client.put(first,json=dict(session=session,sequence=2,position=95,duration=1430)).status_code,200)
        self.assertEqual(client.get('/resume').json()['episode_id'], second_ids[0])

    def test_mobile_compatible_stream_converts_hevc_and_supports_ranges(self):
        from fractions import Fraction

        import av

        path, ids = test_home_screen.HomeTests.episode(self)
        with av.open(str(path), 'w', format='matroska') as fixture:
            video = fixture.add_stream('libx265', rate=24)
            video.width, video.height, video.pix_fmt = 1920, 1080, 'yuv420p10le'
            video.options = {'preset':'ultrafast','x265-params':'pools=1:frame-threads=1:log-level=error'}
            audio = fixture.add_stream('aac', rate=48000)
            audio.layout = 'mono'
            for index in range(24):
                picture = av.VideoFrame(video.width,video.height,video.pix_fmt)
                for plane in picture.planes:plane.update(b'\x00\x02'*(plane.buffer_size//2))
                picture.pts, picture.time_base = index, Fraction(1,24)
                for packet in video.encode(picture):fixture.mux(packet)
                sound = av.AudioFrame(format='fltp',layout='mono',samples=2000)
                sound.planes[0].update(bytes(sound.planes[0].buffer_size))
                sound.sample_rate, sound.pts, sound.time_base = 48000,index*2000,Fraction(1,48000)
                for packet in audio.encode(sound):fixture.mux(packet)
            for stream in (video,audio):
                for packet in stream.encode():fixture.mux(packet)
        original = path.read_bytes()
        code = 'AV48PF12'
        with TestClient(mobile.create_api(code),base_url='https://testserver',client=('192.168.0.23',50000)) as client:
            target = f'/streams/{ids[0]}/compatible'
            prepare = f'/playback/{ids[0]}/compatibility'
            self.assertEqual(client.get(target).status_code,401)
            token = client.post('/pair',json={'code':code}).json()['token']
            client.headers['Authorization'] = f'Bearer {token}'
            self.assertEqual(client.post(prepare).json()['state'],'preparing')
            deadline = time.monotonic()+15
            while (state := client.get(prepare).json()['state'])=='preparing' and time.monotonic()<deadline:
                time.sleep(.05)
            self.assertEqual(state,'ready')
            self.assertEqual(client.post(prepare).json()['state'],'ready')
            response = client.get(target)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['content-type'],'video/mp4')
            with av.open(io.BytesIO(response.content)) as converted:
                self.assertEqual(converted.streams.video[0].codec_context.name,'h264')
                self.assertEqual(converted.streams.video[0].pix_fmt,'yuv420p')
                self.assertEqual((converted.streams.video[0].width,converted.streams.video[0].height),(1280,720))
                self.assertEqual(converted.streams.audio[0].codec_context.name,'aac')
                self.assertEqual(len(list(converted.decode(video=0))),24)
            partial = client.get(target,headers={'Range':'bytes=4-7'})
            self.assertEqual((partial.status_code,partial.content),(206,b'ftyp'))
        self.assertEqual(path.read_bytes(),original)

    def test_hls_segments_resume_isolation_and_stopped_cleanup(self):
        from array import array
        from fractions import Fraction

        import av

        from app.core import mobile_hls

        path, ids = test_home_screen.HomeTests.episode(self)
        with av.open(str(path),'w',format='matroska') as fixture:
            video=fixture.add_stream('libx264',rate=8)
            video.width,video.height,video.pix_fmt=64,48,'yuv420p'
            audio=fixture.add_stream('aac',rate=48000)
            audio.layout='mono'
            audio.metadata['language']='jpn'
            alternate=fixture.add_stream('aac',rate=48000)
            alternate.layout='mono'
            alternate.metadata['language']='eng'
            subtitles=fixture.add_stream('ass')
            subtitles.time_base=Fraction(1,1000)
            subtitles.metadata['language']='eng'
            cue=av.Packet('0,0,Default,,0,0,0,,{\\i1}Hello—world, déjà vu\\Nこんにちは'.encode())
            cue.stream=subtitles
            cue.time_base=Fraction(1,1000)
            cue.pts=cue.dts=3000
            cue.duration=1500
            signal=array('f',[.2]*32+[-.2]*32)
            signal=(signal*94)[:6000].tobytes()
            for index in range(216):
                frame=av.VideoFrame(video.width,video.height,video.pix_fmt)
                for plane in frame.planes:plane.update(bytes(plane.buffer_size))
                frame.pts,frame.time_base=index,Fraction(1,8)
                for packet in video.encode(frame):fixture.mux(packet)
                sound=av.AudioFrame(format='fltp',layout='mono',samples=6000)
                sound.planes[0].update(bytes(sound.planes[0].buffer_size))
                sound.sample_rate,sound.pts,sound.time_base=48000,index*6000,Fraction(1,48000)
                for packet in audio.encode(sound):fixture.mux(packet)
                dub=av.AudioFrame(format='fltp',layout='mono',samples=6000)
                dub.planes[0].update(signal)
                dub.sample_rate,dub.pts,dub.time_base=48000,index*6000,Fraction(1,48000)
                for packet in alternate.encode(dub):fixture.mux(packet)
                if index==24:fixture.mux(cue)
            for stream in (video,audio,alternate):
                for packet in stream.encode():fixture.mux(packet)
        original=path.read_bytes()
        manager=mobile_hls.HlsStreams()
        manager._amd=False
        code='AV48PF12'
        with patch.object(mobile,'HlsStreams',return_value=manager), patch.object(mobile_hls,'STOP_GRACE',.15), patch.object(mobile_hls,'SEEK_GRACE',.15):
            with TestClient(mobile.create_api(code),base_url='https://testserver',client=('192.168.0.23',50000)) as client:
                other=client.post('/pair',json={'code':code}).json()['token']
                owner=client.post('/pair',json={'code':code}).json()['token']
                client.headers['Authorization']=f'Bearer {owner}'
                playback=client.post(f'/playback/{ids[0]}/start')
                self.assertEqual(playback.status_code,200)
                duration=playback.json()['duration']
                self.assertAlmostEqual(duration,27,delta=.1)
                tracks=playback.json()['tracks']
                self.assertEqual([track['language'] for track in tracks['audio']],['jpn','eng'])
                subtitle_id=tracks['subtitles'][0]['id']
                captions=client.get(f'/playback/{ids[0]}/subtitles/{subtitle_id}')
                self.assertEqual(captions.status_code,200)
                self.assertEqual(captions.json()[0]['text'],'Hello—world, déjà vu\nこんにちは')
                self.assertAlmostEqual(captions.json()[0]['start'],3,delta=.1)
                self.assertAlmostEqual(captions.json()[0]['end'],4.5,delta=.1)
                self.assertEqual(client.get(f'/playback/{ids[0]}/subtitles/0').status_code,422)
                self.assertEqual(client.post(f'/streams/{ids[0]}/hls',json={'audio_track':subtitle_id}).status_code,422)
                start=client.post(f'/streams/{ids[0]}/hls',json={'position':2})
                self.assertEqual(start.status_code,200)
                identifier=start.json()['id']
                route=f'/hls/{identifier}'
                deadline=time.monotonic()+10
                while (state:=client.get(f'{route}/status').json())['state']=='preparing' and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertEqual((state['state'],state['offset']),('ready',2))
                self.assertEqual(state['duration'],duration)
                self.assertGreaterEqual(state['available_until'],6)
                manifest=client.get(state['playlist'])
                self.assertEqual(manifest.status_code,200)
                self.assertIn('#EXTINF:4.000000,\nsegment/000000',manifest.text)
                self.assertNotIn('.ts',manifest.text)
                denied=client.get(f'{route}/segment/000000',headers={'Authorization':f'Bearer {other}'})
                self.assertEqual(denied.status_code,404)
                segment=client.get(f'{route}/segment/000000')
                self.assertEqual((segment.status_code,segment.headers['content-type']),(200,'video/mp2t'))
                with av.open(io.BytesIO(segment.content)) as stream:
                    self.assertEqual(stream.streams.video[0].codec_context.name,'h264')
                    self.assertEqual(stream.streams.audio[0].codec_context.name,'aac')
                directory=manager._streams[identifier].directory
                self.assertEqual(client.post(f'{route}/heartbeat',json={'paused':True}).status_code,200)
                deadline=time.monotonic()+10
                while not (paused:=client.get(f'{route}/status').json())['complete'] and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertTrue(paused['complete'])
                self.assertAlmostEqual(paused['available_until'],duration,delta=.2)
                self.assertTrue(directory.is_dir())
                seek={'position':26,'previous':identifier,'audio_track':tracks['audio'][1]['id']}
                endpoint=f'/streams/{ids[0]}/hls'
                denied=client.post(endpoint,json=seek,headers={'Authorization':f'Bearer {other}'})
                self.assertEqual(denied.status_code,404)
                replacement=client.post(endpoint,json=seek)
                self.assertEqual(replacement.status_code,200)
                self.assertEqual(client.get(f'{route}/playlist').status_code,404)
                new_identifier=replacement.json()['id']
                new_route=f'/hls/{new_identifier}'
                deadline=time.monotonic()+10
                while (tail:=client.get(f'{new_route}/status').json())['state']=='preparing' and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertEqual((tail['state'],tail['offset'],tail['duration']),('ready',26,duration))
                self.assertGreater(tail['available_until'],26)
                tail_segment=client.get(f'{new_route}/segment/000000')
                with av.open(io.BytesIO(tail_segment.content)) as dub:
                    peak=0
                    for frame in dub.decode(audio=0):
                        samples=array('f')
                        samples.frombytes(bytes(frame.planes[0])[:frame.samples*4])
                        peak=max(peak,max(map(abs,samples),default=0))
                    self.assertGreater(peak,.05)
                new_directory=manager._streams[new_identifier].directory
                self.assertEqual(client.post(f'{new_route}/stop').status_code,200)
                self.assertEqual(client.get(f'{new_route}/playlist').status_code,404)
                deadline=time.monotonic()+5
                while (directory.exists() or new_directory.exists()) and time.monotonic()<deadline:time.sleep(.05)
                self.assertFalse(directory.exists())
                self.assertFalse(new_directory.exists())
        self.assertEqual(path.read_bytes(),original)

    def test_concurrent_retries_create_one_download(self):
        client, _ = self.client()
        items = []
        payload = dict(request_id='unique-mobile-request', franchise_id=self.fid,
                       magnet='magnet:?xt=urn:btih:' + 'a' * 40, season=2, episodes=[8])

        def add_job(fid, entries):
            items.append(dict(id='job-id', fid=fid, origin=entries[0]['origin']))

        submit = Mock(side_effect=add_job)
        with patch.object(mobile.download_discovery, 'submit', submit), patch.object(mobile.downloads, 'jobs', lambda: items[:]):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _: client.post('/downloads', json=payload), range(2)))
            duplicate_id = client.post('/downloads', json={**payload, 'episodes': [9]})

        self.assertEqual([response.json() for response in responses], [{'id': 'job-id'}, {'id': 'job-id'}])
        submit.assert_called_once()
        self.assertEqual(duplicate_id.status_code, 409)

    def test_release_import_updates_the_same_library_and_notifies_desktop_once(self):
        imported = Mock()
        client, _ = self.client(imported)
        media = {'id': 12345, 'title': {'english': 'New anime'}, 'status': 'NOT_YET_RELEASED'}
        with patch.object(mobile.anilist_client, 'get_anime_by_id', return_value=media):
            self.assertEqual(client.get('/discover/12345').json()['title'], 'New anime')
            self.assertIsNone(db.get_franchise_by_anilist_id(12345))
            first = client.post('/discover/12345/import').json()
            second = client.post('/discover/12345/import').json()
        fid = first['id']
        self.assertTrue(first['added'])
        self.assertEqual(second, {'id': fid, 'added': False})
        self.assertEqual(db.get_franchise(fid)['watch_status'], 'WATCHING')
        self.assertIn(fid, [row['id'] for row in client.get('/updates').json()])
        imported.assert_called_once_with(fid)

    def test_readding_removed_release_restores_its_details_and_preserves_history(self):
        from app.core.library_removal import remove_entry

        root = Path(self.temp.name) / 'Removed anime'
        root.mkdir()
        fid = db.upsert_franchise(dict(anilist_id=12345, display_title='Removed anime',
                                      root_folder_path=str(root), watch_status='WATCHED', user_notes='Keep this'))
        other_root = Path(self.temp.name) / 'Other removed anime'
        other_root.mkdir()
        other = db.upsert_franchise(dict(anilist_id=12346, display_title='Other removed anime',
                                        root_folder_path=str(other_root)))
        remove_entry(fid)
        remove_entry(other)
        self.assertNotIn(12345, mobile.release_news.library_owners())
        client, _ = self.client()
        self.assertEqual(client.get(f'/library/{fid}').status_code,404)

        media = {'id':12345,'title':{'english':'Removed anime'}}
        with patch.object(mobile.anilist_client,'get_anime_by_id',return_value=media):
            self.assertEqual(client.post('/discover/12345/import').json(),{'id':fid,'added':True})
            self.assertEqual(client.post('/discover/12345/import').json(),{'id':fid,'added':False})
        details = client.get(f'/library/{fid}')
        self.assertEqual(details.status_code,200)
        self.assertEqual(details.json()['watch_status'],'WATCHED')
        self.assertEqual(db.get_franchise(fid)['user_notes'],'Keep this')
        self.assertEqual(client.get(f'/library/{other}').status_code,404)
        self.assertEqual(json.loads(db.get_state('library.removed_roots')),[str(other_root.resolve())])

    def test_readding_release_cannot_restore_locked_adult_owner(self):
        fid = db.upsert_franchise(dict(display_title='Private library entry',is_adult=1))
        db.upsert_season(dict(franchise_id=fid,season_number=1,anilist_id=12345))
        db.set_state('library.removed_ids',json.dumps([fid]))
        client, _ = self.client()
        media = {'id':12345,'title':{'english':'Linked release'},'isAdult':False}
        with patch.object(mobile.anilist_client,'get_anime_by_id',return_value=media):
            response = client.post('/discover/12345/import')
        self.assertEqual(response.status_code,403)
        self.assertEqual(json.loads(db.get_state('library.removed_ids')),[fid])
        self.assertEqual(client.get(f'/library/{fid}').status_code,404)

    def test_different_requests_cannot_queue_overlapping_episodes(self):
        client, _ = self.client()
        payload = dict(franchise_id=self.fid, season=2, episodes=[8])
        adapter = Mock()
        adapter.prepare.side_effect = lambda job, source: job.update(torrent_identity=source)

        def request(index):
            return client.post('/downloads', json={**payload, 'request_id': f'independent-request-{index}',
                               'magnet': 'magnet:?xt=urn:btih:' + ('a' if index == 0 else 'b') * 40})

        settings = {'enabled': True, 'destination': str(Path(self.temp.name) / 'downloads')}
        with patch.object(mobile.downloads, 'settings', return_value=settings), patch('app.core.builtin_torrents.engine', return_value=adapter):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(request, range(2)))
            self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
            self.assertEqual(len(mobile.downloads.jobs()), 1)
        adapter.attach.assert_called_once()

"""Authenticated, HTTPS-only Android companion API for a single Windows library."""
import asyncio
import hashlib
import json
import socket
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import date, timedelta
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from app import db
from app.core import adult_content, anilist_client, calendar_view, download_discovery, download_queue, downloads, playback, release_news
from app.core.mobile_connection import is_lan
from app.core.mobile_hls import HlsStreams
from app.core.mobile_offline import OfflineJobs
from app.core.mobile_tracks import inspect as inspect_media, subtitle_cues
from app.core.mobile_transcode import CompatibleStreams
from app.core.series import build_groups


class Pairing(BaseModel):
    code: str = Field(pattern=r'^[A-Za-z0-9]{8}$')


class AdultUnlock(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class Checkpoint(BaseModel):
    session: str = Field(min_length=20, max_length=128)
    sequence: int = Field(ge=1, le=2**31-1)
    position: float = Field(ge=0, le=604800)
    duration: float = Field(gt=0, le=604800)


class QueueRequest(BaseModel):
    request_id: str = Field(pattern=r'^[a-zA-Z0-9-]{16,64}$')
    franchise_id: int = Field(ge=1)
    magnet: str = Field(min_length=1, max_length=8192)
    season: int = Field(ge=1, le=100)
    episodes: list[int] = Field(min_length=1, max_length=100)


class ReleaseSearch(BaseModel):
    season: int = Field(ge=1, le=100)
    query: str = Field(default='', max_length=160)


class HlsStart(BaseModel):
    position: float = Field(default=0,ge=0,le=604800)
    previous: str|None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    audio_track: int | None = Field(default=None, ge=0)


class HlsHeartbeat(BaseModel):
    paused: bool = False


class OfflinePrepare(BaseModel):
    episode_id: int = Field(ge=1)


class OfflineCheckpoint(BaseModel):
    episode_id: int = Field(ge=1)
    position: float = Field(ge=0,le=604800)
    duration: float = Field(gt=0,le=604800)
    ts: int = Field(gt=0,le=2**53-1)


class OfflineBatch(BaseModel):
    checkpoints: list[OfflineCheckpoint] = Field(min_length=1,max_length=50)


def _summary(record):
    return dict(id=record['id'],title=record['display_title'],native_title=record.get('title_native'),watch_status=record.get('watch_status'),
                romaji_title=record.get('title_romaji'),user_rating=record.get('user_rating'),
                created_at=record.get('created_at'),total_size_bytes=record.get('total_size_bytes'),
                adult=bool(record.get('is_adult')),storage_state=record.get('storage_state'),
                cover=f"/covers/{record['id']}" if record.get('cover_filename') else None)


def _mobile_groups(include_adult):
    records = db.get_all_franchises(include_adult=include_adult)
    related = list(json.loads(db.get_state('series_relation_cache', '{}')).values())
    overrides = json.loads(db.get_state('series_overrides', '{}'))
    return build_groups(records, related, overrides), {row['id']: row for row in records}


def _discovery_summary(row):
    cover = row.get('coverImage') or {}
    return dict(id=row['id'], title=anilist_client.resolve_display_title(row), native_title=(row.get('title') or {}).get('native'), status=row.get('status'),
                format=row.get('format'), genres=row.get('genres') or [], premiere=row.get('startDate'),adult=row.get('isAdult'),
                cover=cover.get('extraLarge') or cover.get('large') or cover.get('medium'))


def _episode_files(*, franchise_ids=(), episode_id=None):
    criterion='e.id=?' if episode_id is not None else 's.franchise_id IN ('+','.join('?' for _ in franchise_ids)+')'
    with closing(db.get_connection()) as conn:
        return [dict(row) for row in conn.execute(f"""SELECT e.id,
            CASE WHEN e.mapping_verified=1 THEN COALESCE(e.release_number,e.original_number) ELSE e.original_number END AS number,
            s.season_number AS season, f.id AS file_id, s.franchise_id, l.path
            FROM episodes e JOIN file_episodes fe ON fe.episode_id=e.id
            JOIN physical_files f ON f.id=fe.file_id JOIN file_locations l ON l.file_id=f.id
            JOIN seasons s ON s.id=f.season_id WHERE {criterion} AND f.availability='AVAILABLE'
            ORDER BY s.season_number,number,e.id,f.id""",(episode_id,) if episode_id is not None else franchise_ids)]


def _episode_payload(row, progress):
    return dict(id=row['id'], season=row['season'], number=row['number'],
                playback_url=f"/streams/{row['id']}", progress=progress)


def _submit_once(body):
    from app.core.magnet_capture import validate
    source=validate(body.magnet)
    numbers=sorted(set(body.episodes))
    if any(n<1 or n>9999 for n in numbers):raise ValueError('Choose episode numbers between 1 and 9999.')
    keys=[download_discovery.episode_key(False,body.season,n,'EPISODE') for n in numbers]
    origin='mobile:'+body.request_id
    fingerprint=hashlib.sha256(json.dumps([body.franchise_id,source['identity'],keys]).encode()).hexdigest()
    receipt_key='mobile.queue.receipt:'+body.request_id
    with downloads._lock:
        previous=json.loads(db.get_state(receipt_key,'null'))
        if previous:
            if previous['fingerprint']!=fingerprint:raise ValueError('That request ID was already used for a different download.')
            return previous['id']
        job=next((row for row in downloads.jobs() if row.get('origin')==origin),None)
        if job:
            if job['fid']!=body.franchise_id or job.get('source_identity')!=source['identity'] or job.get('episode_keys')!=keys:
                raise ValueError('That request ID was already used for a different download.')
            if not job.get('submission_confirmed'):
                raise ValueError('This transfer needs review. Open the existing entry in Downloads on the PC.')
        else:
            download_discovery.submit(body.franchise_id,[dict(magnet=body.magnet,season=body.season,episode_keys=keys,
                title=source.get('name') or 'Mobile download',continuous=False,assignment_version=1,origin=origin)])
            job=next(row for row in downloads.jobs() if row.get('origin')==origin)
        db.set_state(receipt_key,json.dumps(dict(fingerprint=fingerprint,id=job['id'])))
        return job['id']


def create_api(pairing_code,on_imported=None):
    compatible=CompatibleStreams()
    hls=HlsStreams()
    offline=OfflineJobs()

    @asynccontextmanager
    async def lifespan(_app):
        try:yield
        finally:
            hls.close()
            compatible.close()
            offline.close()

    api=FastAPI(title='Anime Vault Mobile',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    sessions={}
    failed_pairings={}
    lock=threading.Lock()

    @api.middleware('http')
    async def secure_transport(request,call_next):
        if request.url.scheme!='https':return JSONResponse({'detail':'HTTPS required'},status_code=400)
        if not request.client or not is_lan(request.client.host):
            return JSONResponse({'detail':'Connect from the local network.'},status_code=403)
        response=await call_next(request)
        response.headers['Cache-Control']='private, no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        return response

    def device(authorization: str=Header(default='')):
        with lock:
            session=sessions.get(authorization.removeprefix('Bearer ')) if authorization.startswith('Bearer ') else None
            if session is None or time.monotonic()>=session['expires']:
                raise HTTPException(401,'Pair with Anime Vault on your PC.')
            return session

    def adult_allowed(session):
        return (time.monotonic()<session['adult_until'] and
                session.get('password_version')==db.get_state('adult_lock.hash'))

    def visible(fid,session):
        record=db.get_franchise(fid)
        removed=json.loads(db.get_state('library.removed_ids','[]'))
        if not record or fid in removed or (record.get('is_adult') and not adult_allowed(session)):
            raise HTTPException(404,'Anime is unavailable.')
        return record

    def playable_episode(episode_id,session,source=None):
        last_file_id=db.get_state('last_file_id')
        rows=sorted(_episode_files(episode_id=episode_id),key=lambda row:str(row['file_id'])!=last_file_id)
        for row in rows:
            try:visible(row['franchise_id'],session)
            except HTTPException:continue
            path=Path(row['path'])
            if source is not None and path!=source:
                continue
            from app.config import VIDEO_EXTENSIONS
            if path.suffix.lower() in VIDEO_EXTENSIONS and path.is_file():return row, path
        raise HTTPException(404,'No playable file is available.')

    def video(episode_id,session):
        return playable_episode(episode_id,session)[1]

    @api.post('/pair')
    def pair(body: Pairing, request: Request):
        with lock:
            now=time.monotonic()
            for host, (_, expiry) in list(failed_pairings.items()):
                if expiry<=now:del failed_pairings[host]
            host=request.client.host
            attempts, expiry=failed_pairings.get(host,(0,now+60))
            if attempts>=5:
                raise HTTPException(429,'Too many pairing attempts. Wait a minute and try again.')
            if not secrets.compare_digest(body.code.upper().encode(),pairing_code.encode()):
                failed_pairings[host]=(attempts+1,expiry)
                raise HTTPException(401,'Incorrect pairing code.')
            failed_pairings.pop(host,None)
            for key in list(sessions):
                if sessions[key]['expires']<=now:del sessions[key]
            if len(sessions)>=32:raise HTTPException(429,'Too many paired sessions.')
            token=secrets.token_urlsafe(32)
            sessions[token]=dict(expires=now+86400*30,adult_until=0,next_attempt=0)
        return {'token':token}

    @api.get('/session')
    def session_status(session=Depends(device)):
        allowed = adult_allowed(session)
        return {'adult':allowed,'password_configured':adult_content.is_password_configured(),
                'adult_remaining_ms':max(0,int((session['adult_until']-time.monotonic())*1000)) if allowed else 0,
                'server_time_ms':time.time_ns()//1_000_000}

    @api.post('/adult/unlock')
    def unlock(body: AdultUnlock,session=Depends(device)):
        with lock:
            now=time.monotonic()
            if now<session['next_attempt']:raise HTTPException(429,'Wait a few seconds and try again.')
            session['next_attempt']=now+5
        version=db.get_state('adult_lock.hash')
        if not version or not adult_content.verify_password(body.password) or version!=db.get_state('adult_lock.hash'):
            raise HTTPException(403,'Adult password is incorrect or has not been set on the PC.')
        with lock:
            session.update(adult_until=time.monotonic()+1800,password_version=version)
        return {'adult':True}

    @api.post('/adult/lock')
    def lock_adult(session=Depends(device)):
        with lock:session['adult_until']=0
        return {'adult':False}

    @api.get('/library')
    def library(search: str='',watch_status: str|None=None,library_filter: str|None=None,
                sort_by: str='display_title',sort_order: str='ASC',session=Depends(device)):
        groups, members = _mobile_groups(adult_allowed(session))
        search = search[:120].casefold()
        dispositions = db.update_dispositions() if library_filter == 'UPDATE' else {}

        def matches(row):
            if watch_status and row.get('watch_status') != watch_status:return False
            if search and not any(search in (row.get(field) or '').casefold() for field in ('display_title','title_romaji','title_native')):return False
            if library_filter == 'ON_DISK':return row.get('storage_state') in ('ON_DISK','PARTIALLY_ON_DISK')
            if library_filter == 'WATCHED_REMOVED':return row.get('storage_state') == 'WATCHED_REMOVED'
            if library_filter == 'UPDATE':return db.has_pending_update(row, dispositions.get(row['id'],'new'))
            if library_filter == 'REVIEW':return bool(row.get('needs_review'))
            return True

        rows = [group for group in groups if any(matches(members[fid]) for fid in group['series_member_ids'])]
        field = sort_by if sort_by in ('display_title','user_rating','total_size_bytes','created_at','watch_status') else 'display_title'
        rows.sort(key=lambda row: (row['display_title'].casefold(), row['id']))
        rows.sort(key=lambda row: (row.get(field) or 0) if field in ('user_rating','total_size_bytes') else (row.get(field) or '').casefold(),
                  reverse=sort_order.upper()=='DESC')
        return [_summary(row) for row in rows]

    @api.get('/library/{fid}')
    def details(fid: int,session=Depends(device)):
        record=visible(fid,session)
        groups, _ = _mobile_groups(adult_allowed(session))
        series=next((row for row in groups if fid in row['series_member_ids']),None)
        members=[]
        for member in (series or {}).get('series_member_ids',[fid]):
            try:visible(member,session)
            except HTTPException:continue
            members.append(member)
        episodes={}
        for row in _episode_files(franchise_ids=tuple(members)):
            if row['id'] not in episodes:
                episodes[row['id']]=_episode_payload(row,playback.saved_progress([row['id']]))
        return {**_summary(record),'synopsis':record.get('synopsis') or '', 'episodes':list(episodes.values()),
                'english_title':record.get('title_en'),'romaji_title':record.get('title_romaji')}

    @api.get('/covers/{fid}')
    def cover(fid: int,session=Depends(device)):
        from app.config import COVERS_DIR
        name=visible(fid,session).get('cover_filename')
        path=(COVERS_DIR/name).resolve() if name else COVERS_DIR
        if not path.is_relative_to(COVERS_DIR.resolve()) or not path.is_file():raise HTTPException(404,'Cover unavailable.')
        return FileResponse(path)

    @api.get('/streams/{episode_id}')
    def stream(episode_id: int,session=Depends(device)):
        return FileResponse(video(episode_id,session))

    def hls_stream(key,session,paused=None):
        try:stream=hls.get(key,session,paused)
        except KeyError as error:raise HTTPException(404,'This stream is no longer available.') from error
        playable_episode(stream.episode_id,session,source=stream.source)
        return stream

    @api.post('/streams/{episode_id}/hls')
    def open_hls(episode_id: int,body: HlsStart,session=Depends(device)):
        source=video(episode_id,session)
        try:key=hls.start(episode_id,session,source,body.position,body.previous,body.audio_track)
        except KeyError as error:raise HTTPException(404,'The previous stream is no longer available.') from error
        except ValueError as error:raise HTTPException(422,str(error)) from error
        except FileNotFoundError as error:raise HTTPException(503,str(error)) from error
        except RuntimeError as error:raise HTTPException(409,str(error)) from error
        except OSError as error:raise HTTPException(503,'The PC could not start FFmpeg.') from error
        return {'id':key}

    @api.get('/hls/{key}/status')
    def hls_status(key: str,session=Depends(device)):
        stream=hls_stream(key,session)
        complete=bool(stream.process and stream.process.poll()==0)
        return {'state':hls.state(stream),'offset':stream.offset,'duration':stream.duration,'encoder':stream.encoder,
                'available_until':hls.available_until(stream),'complete':complete,
                'playlist':f'/hls/{key}/playlist'}

    @api.post('/hls/{key}/heartbeat')
    def hls_heartbeat(key: str,body: HlsHeartbeat,session=Depends(device)):
        hls_stream(key,session,body.paused)
        return {'active':True}

    @api.post('/hls/{key}/stop')
    def stop_hls(key: str,session=Depends(device)):
        try:hls.stop(key,session)
        except KeyError:pass
        return {'stopped':True}

    @api.get('/hls/{key}/playlist')
    def hls_playlist(key: str,session=Depends(device)):
        stream=hls_stream(key,session)
        try:payload=hls.playlist_text(stream)
        except OSError as error:raise HTTPException(404,'The first segment is still being encoded.') from error
        return Response(payload,media_type='application/vnd.apple.mpegurl')

    @api.get('/hls/{key}/segment/{number}')
    def hls_segment(key: str,number: int,session=Depends(device)):
        stream=hls_stream(key,session)
        path=stream.directory/f'segment-{number:06d}.ts'
        if not 0<=number<=999999 or not path.is_file():raise HTTPException(404,'This segment is unavailable.')
        return FileResponse(path,media_type='video/mp2t')

    @api.post('/playback/{episode_id}/compatibility')
    def prepare_compatible(episode_id: int,audio_track: int | None=Query(None,ge=0),session=Depends(device)):
        source=video(episode_id,session)
        if audio_track is not None and not any(track['id']==audio_track for track in inspect_media(source)[1]['audio']):
            raise HTTPException(422,'That audio track is unavailable for this episode.')
        try:state=compatible.prepare(source,audio_track)
        except OSError as error:raise HTTPException(503,'The PC could not prepare a temporary video. Check that it has free disk space.') from error
        if state=='busy':raise HTTPException(409,'The PC is preparing another episode. Try again when it finishes.')
        return {'state':state}

    @api.get('/playback/{episode_id}/compatibility')
    def compatible_status(episode_id: int,audio_track: int | None=Query(None,ge=0),session=Depends(device)):
        source=video(episode_id,session)
        try:state,_=compatible.lookup(source,audio_track)
        except FileNotFoundError as error:raise HTTPException(404,'The original episode is no longer available.') from error
        return {'state':state}

    @api.get('/streams/{episode_id}/compatible')
    def compatible_stream(episode_id: int,audio_track: int | None=Query(None,ge=0),session=Depends(device)):
        source=video(episode_id,session)
        try:_,path=compatible.lookup(source,audio_track)
        except FileNotFoundError as error:raise HTTPException(404,'The original episode is no longer available.') from error
        if not path or not path.is_file():raise HTTPException(404,'The compatible video is not ready.')
        return FileResponse(path,media_type='video/mp4')

    @api.post('/playback/{episode_id}/start')
    def start(episode_id: int,session=Depends(device)):
        source=video(episode_id,session)
        duration,tracks=inspect_media(source)
        return {'session':playback.claim_progress([episode_id]),'progress':playback.saved_progress([episode_id]),
                'duration':duration,'tracks':tracks}

    @api.get('/playback/{episode_id}/subtitles/{track_id}')
    def subtitles(episode_id: int,track_id: int,session=Depends(device)):
        source=video(episode_id,session)
        try:return subtitle_cues(source,track_id)
        except ValueError as error:raise HTTPException(422,'This subtitle track could not be read.') from error
        except OSError as error:raise HTTPException(503,'The PC could not read the subtitles.') from error

    @api.put('/playback/{episode_id}')
    def checkpoint(episode_id: int,body: Checkpoint,session=Depends(device)):
        episode,_=playable_episode(episode_id,session)
        if not playback.save_progress([episode_id],body.position,body.duration,session=body.session,
                                      sequence=body.sequence,remember=True,file_id=episode['file_id']):
            raise HTTPException(409,'A newer playback update already exists.')
        return {'saved':True}

    @api.post('/playback/progress/batch')
    def sync_offline_progress(body: OfflineBatch,session=Depends(device)):
        results = []
        for item in body.checkpoints:
            try:
                episode,_ = playable_episode(item.episode_id,session)
            except HTTPException:
                results.append('unavailable')
                continue
            if item.ts > time.time_ns()//1_000_000:
                results.append('future_timestamp')
                continue
            saved = playback.save_progress([item.episode_id],item.position,item.duration,offline_at=item.ts,
                                           remember=True,file_id=episode['file_id'])
            results.append('saved' if saved else 'stale')
        return {'results':results}

    def offline_job(job_id,session,ready=False):
        try:
            job = offline.get(job_id,session)
        except KeyError as error:
            raise HTTPException(404,'Offline preparation expired. Prepare this episode again.') from error
        record,_ = playable_episode(job.episode_id,session,source=job.source)
        if ready and job.state != 'ready':
            raise HTTPException(409,'The offline copy is still preparing.')
        return job,record

    @api.post('/offline/prepare')
    def prepare_offline(body: OfflinePrepare,session=Depends(device)):
        _,source = playable_episode(body.episode_id,session)
        try:
            job = offline.prepare(session,body.episode_id,source)
        except (RuntimeError,OSError) as error:
            raise HTTPException(409,'Unable to prepare this offline copy. Check the episode on your PC.') from error
        return {'id':job.id,'state':job.state}

    @api.get('/offline/status/{job_id}')
    def offline_status(job_id: str,session=Depends(device)):
        job,_ = offline_job(job_id,session)
        return {'state':job.state,'progress':job.progress}

    @api.get('/offline/manifest/{episode_id}')
    def offline_manifest(episode_id: int,job_id: str,session=Depends(device)):
        job,record = offline_job(job_id,session,ready=True)
        if job.episode_id != episode_id:
            raise HTTPException(404,'Offline copy does not match this episode.')
        anime = visible(record['franchise_id'],session)
        return {**job.manifest,'job_id':job.id,'episode_id':episode_id,'season':record['season'],
                'number':record['number'],'anime':{**_summary(anime),'synopsis':anime.get('synopsis') or '',
                       'title_romaji':anime.get('title_romaji')},'progress':playback.saved_progress([episode_id])}

    @api.get('/offline/file/{job_id}')
    def offline_file(job_id: str,sha256: str,session=Depends(device)):
        job,_ = offline_job(job_id,session,ready=True)
        if not secrets.compare_digest(job.manifest['sha256'],sha256):
            raise HTTPException(412,'The offline file changed. Start this transfer again.')
        return FileResponse(job.video,media_type='video/mp4')

    @api.get('/offline/subtitle/{job_id}/{track_id}')
    def offline_subtitle(job_id: str,track_id: int,session=Depends(device)):
        job,_ = offline_job(job_id,session,ready=True)
        path = job.directory / f'{track_id}.vtt'
        if not path.is_file():
            raise HTTPException(404,'Offline subtitle unavailable.')
        return FileResponse(path,media_type='text/vtt')

    @api.post('/offline/complete/{job_id}')
    def complete_offline(job_id: str,session=Depends(device)):
        job,_ = offline_job(job_id,session,ready=True)
        offline.finish(job)
        return {'ok':True}

    @api.get('/offline/validate/{episode_id}')
    def validate_offline(episode_id: int,version: str,session=Depends(device)):
        from app.core.mobile_offline import source_version
        _,source = playable_episode(episode_id,session)
        return {'unchanged':secrets.compare_digest(source_version(source),version)}

    @api.get('/updates')
    def updates(session=Depends(device)):
        choices=db.update_dispositions()
        return [{**_summary(row),'changes':row.get('update_details')} for row in db.get_all_franchises(include_adult=adult_allowed(session))
                if db.has_pending_update(row,choices.get(row['id'],'new'))]

    @api.get('/resume')
    def resume(session=Depends(device)):
        state=playback.last_progress(include_adult=adult_allowed(session))
        if not state.get('episode_id') or not state.get('fid'):return None
        try:
            episode,_=playable_episode(state['episode_id'],session)
            title=visible(episode['franchise_id'],session)
        except HTTPException:return None
        progress={'position':state['position'],'duration':state['duration']}
        return {'anime':_summary(title),'episode_id':episode['id'],'number':episode['number'],'season':episode['season'],
                **progress,'episode':_episode_payload(episode,progress)}

    @api.get('/calendar')
    def calendar(week: int=Query(0,ge=-104,le=104),session=Depends(device)):
        today=date.today()
        first=today-timedelta(days=today.weekday())+timedelta(weeks=week)
        dates=[(first+timedelta(days=day)).isoformat() for day in range(7)]
        entries=calendar_view.entries(first,first+timedelta(days=6),include_adult=adult_allowed(session))
        return {'week':week,'today':today.isoformat(),'days':dates,'entries':[
            {key: entry[key] for key in ('fid','title','episode','date','time','airing_at','release_id')} | {'adult':entry.get('adult')} for entry in entries]}

    @api.get('/discover')
    def discover(upcoming: bool=False,page: int=1,announced: bool=False,sort: str='START_DATE',
                 genre: str|None=None,theme: str|None=None,media_format: str|None=None,
                 start: date|None=None,end: date|None=None,include_adult: bool=True,adult_only: bool=False,
                 session=Depends(device)):
        if not 1<=page<=100:raise HTTPException(422,'Invalid page.')
        year = date.today().year
        if (start is None)!=(end is None) or (start and not date(year-2,1,1)<=start<=end<=date(year+2,12,31)):
            raise HTTPException(422,'Choose a premiere range within two calendar years of this year.')
        can_show=adult_allowed(session)
        try:rows,more=release_news.discover(upcoming=upcoming,page=page,announced=announced,sort=sort,
                genre=genre,theme=theme,media_format=media_format,include_adult=include_adult,adult_only=adult_only,
                date_range=(start,end) if start else None,fetch_missing=True,adult_access=can_show)
        except (ValueError,release_news.CacheMiss) as error:raise HTTPException(503,str(error)) from error
        return {'results':[_discovery_summary(row) for row in rows if (can_show and include_adult) or not row.get('isAdult')],'more':more}

    def discover_media(media_id,session):
        media=anilist_client.get_anime_by_id(media_id)
        if not media or (media.get('isAdult') and not adult_allowed(session)):
            raise HTTPException(404,'Release unavailable.')
        return media

    @api.get('/discover/{media_id}')
    def discover_detail(media_id: int,session=Depends(device)):
        media=discover_media(media_id,session)
        info=anilist_client.extract_franchise_data(media)
        return {**_discovery_summary(media),'title':info['display_title'],'synopsis':info.get('synopsis') or '',
                'status':media.get('status'),'episodes':media.get('episodes')}

    @api.post('/discover/{media_id}/import')
    def import_title(media_id: int,session=Depends(device)):
        media=discover_media(media_id,session)
        try:
            with lock:fid,added=release_news.import_watching(media,allow_adult=adult_allowed(session))
        except PermissionError as error:
            raise HTTPException(403,str(error)) from error
        if added and on_imported:on_imported(fid)
        return {'id':fid,'added':added}

    @api.get('/downloads')
    def transfers(session=Depends(device)):
        items=downloads.jobs()
        download_queue.classify_adult_transfers(items)
        result=[]
        for job in items:
            if job.get('is_adult') and not adult_allowed(session):continue
            progress,downloaded,total=download_queue.progress_values(job)
            fid=job.get('fid')
            result.append(dict(id=job['id'],title=job.get('title'),cover=f'/covers/{fid}' if fid else None,status=download_queue.status(job),progress=progress,
                               downloaded=downloaded,total=total,download_rate=job.get('download_rate') or 0,adult=bool(job.get('is_adult'))))
        return result

    @api.post('/library/{fid}/search-releases')
    def search_releases(fid: int,body: ReleaseSearch,session=Depends(device)):
        title=visible(fid,session)
        configured=downloads.settings()['source']
        sources=download_discovery.sources()
        source=next((row for row in sources if row['url']==configured),None)
        if source is None:raise HTTPException(409,'Configure a download source on the PC first.')
        try:
            result=download_discovery.search(fid,body.season,source,body.query.strip() or title['display_title'])
        except (ValueError,RuntimeError) as error:raise HTTPException(409,str(error)) from error
        return [dict(title=entry['title'],magnet=entry['magnet'],episodes=entry.get('episodes') or [],
                     status=entry.get('status')) for entry in result['results'][:30] if entry.get('magnet','').startswith('magnet:?')]

    @api.post('/downloads')
    def queue(body: QueueRequest,session=Depends(device)):
        visible(body.franchise_id,session)
        try:return {'id':_submit_once(body)}
        except ValueError as error:raise HTTPException(409,str(error)) from error

    return api


def start_server(on_imported=None, *, settings=None):
    """Start the opt-in mobile server alongside the existing loopback bridge."""
    from app.core.mobile_connection import load_settings
    settings = settings if settings is not None else load_settings()
    if not settings.enabled:
        return None
    settings.validate()
    config = uvicorn.Config(create_api(settings.pairing_code, on_imported), host=settings.host, port=settings.port,
                            ssl_certfile=settings.certificate, ssl_keyfile=settings.private_key, ssl_keyfile_password='',
                            proxy_headers=False, access_log=False, timeout_graceful_shutdown=1)
    config.load()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        try:
            listener.bind((settings.host, settings.port))
        except OSError as error:
            if error.errno in (48, 98, 10048):
                raise OSError(f'Port {settings.port} is already in use. Choose another port.') from error
            if error.errno in (49, 99, 10049):
                raise OSError('This IP address is unavailable on the PC. Select Detect IP and apply again.') from error
            raise
        listener.listen()
        startup_finished = threading.Event()

        class ObservedServer(uvicorn.Server):
            async def startup(self, sockets=None):
                try:
                    await super().startup(sockets)
                finally:
                    startup_finished.set()

        server = ObservedServer(config)

        def run():
            with listener:
                if sys.platform == 'win32':
                    # The bundled Proactor can fail socket cleanup when a phone
                    # resets a connection during TLS discovery or playback.
                    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                        runner.run(server.serve(sockets=[listener]))
                else:
                    server.run(sockets=[listener])

        thread = threading.Thread(target=run, name='AnimeVault-Mobile', daemon=True)
        thread.start()
        if not startup_finished.wait(timeout=2) or not server.started:
            server.should_exit = True
            raise OSError('The mobile listener did not start. Check the IP, port, and certificate.')
    except BaseException:
        listener.close()
        raise

    def stop():
        server.should_exit = True
        thread.join(timeout=3)

    return stop


class MobileListener:
    """Apply desktop preferences without stopping the existing loopback API."""

    def __init__(self, on_imported):
        self.on_imported = on_imported
        self.settings = None
        self.stop = None

    def configure(self, settings, *, persist=False):
        from app.core.mobile_connection import save_settings
        settings.validate()
        previous = self.settings
        if previous == settings:
            if persist:
                save_settings(settings)
            return
        self.close()
        try:
            self.stop = start_server(self.on_imported, settings=settings)
            if persist:
                save_settings(settings)
        except (OSError, ValueError):
            self.close()
            if previous and previous.enabled:
                try:
                    self.stop = start_server(self.on_imported, settings=previous)
                except (OSError, ValueError) as error:
                    raise OSError(f'The previous connection could not be restarted. {error}') from error
                self.settings = previous
            raise
        self.settings = settings

    def close(self):
        if self.stop:
            self.stop()
        self.stop = None
        self.settings = None

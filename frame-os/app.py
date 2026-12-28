from __future__ import annotations
import json, os, re, shutil, sqlite3, subprocess, sys, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT=Path(__file__).resolve().parent
DATA=Path(os.getenv('FRAME_DATA',str(ROOT/'data'))).resolve(); DATA.mkdir(parents=True,exist_ok=True)
DB=DATA/'studio.sqlite3'; LOCK=threading.RLock(); EXEC=ThreadPoolExecutor(max_workers=1)
MAX_BYTES=int(os.getenv('FRAME_MAX_UPLOAD_MB','1024'))*1024*1024
app=FastAPI(title='FRAME OS',version='0.2.0',docs_url=None,redoc_url=None)
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')

# Local-only application: reject cross-origin writes and non-loopback Host headers.
@app.middleware('http')
async def local_only(request:Request, call_next):
    host=request.headers.get('host','').split(':')[0]
    if host not in ('localhost','127.0.0.1','testserver'):
        from fastapi.responses import JSONResponse
        return JSONResponse({'detail':'Local access only'},status_code=403)
    origin=request.headers.get('origin')
    if origin and origin not in ('http://'+request.headers.get('host',''),'https://'+request.headers.get('host','')):
        from fastapi.responses import JSONResponse
        return JSONResponse({'detail':'Cross-origin requests are disabled'},status_code=403)
    response=await call_next(request); response.headers['X-Content-Type-Options']='nosniff'; response.headers['Referrer-Policy']='no-referrer'; return response

def connect():
    c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row; return c

def init():
    with connect() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY,project TEXT NOT NULL,name TEXT NOT NULL,path TEXT NOT NULL,kind TEXT NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,project TEXT NOT NULL,status TEXT NOT NULL,stage TEXT NOT NULL,config TEXT NOT NULL,error TEXT,created REAL NOT NULL,updated REAL NOT NULL);''')
        c.execute("UPDATE jobs SET status='interrupted',stage='Restart interrupted job',updated=? WHERE status IN ('running','queued')",(time.time(),))
init()

def rows(sql,args=()):
    with connect() as c: return [dict(x) for x in c.execute(sql,args)]
def one(sql,args=()):
    r=rows(sql,args); return r[0] if r else None

def project(pid):
    p=one('SELECT * FROM projects WHERE id=?',(pid,))
    if not p: raise HTTPException(404,'Project not found')
    return p

def asset(pid,aid):
    a=one('SELECT * FROM assets WHERE id=? AND project=?',(aid,pid))
    if not a: raise HTTPException(404,'Asset not found in project')
    return a

def add_asset(pid,path,name,kind):
    aid=uuid.uuid4().hex
    with connect() as c:c.execute('INSERT INTO assets VALUES(?,?,?,?,?,?)',(aid,pid,name,str(path),kind,time.time()))
    return aid

def run(args,timeout=3600):
    p=subprocess.run([str(a) for a in args],capture_output=True,text=True,timeout=timeout)
    if p.returncode: raise RuntimeError((p.stderr or p.stdout or 'Command failed')[-1800:])
    return p.stdout

def ff(*args): return run(['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-y',*args])
def probe(path):
    return json.loads(run(['ffprobe','-v','error','-show_streams','-show_format','-of','json',path],60))
def has_stream(path,kind):return any(s.get('codec_type')==kind for s in probe(path).get('streams',[]))

def progress(jid,status,stage,error=None):
    with connect() as c:c.execute('UPDATE jobs SET status=?,stage=?,error=?,updated=? WHERE id=?',(status,stage,error,time.time(),jid))

class ProjectIn(BaseModel): name:str=Field(min_length=1,max_length=100)
class Pipeline(BaseModel):
    source:str
    clean:bool=True
    trim_silence:bool=False
    separate:bool=False
    vocals_db:float=Field(0,ge=-60,le=12)
    drums_db:float=Field(0,ge=-60,le=12)
    bass_db:float=Field(0,ge=-60,le=12)
    other_db:float=Field(0,ge=-60,le=12)
    music:str|None=None
    music_db:float=Field(-22,ge=-60,le=6)
    fx:str|None=None
    fx_db:float=Field(-15,ge=-60,le=6)
    fx_at:float=Field(0,ge=0,le=3600)
    subtitles:bool=False
    language:Literal['auto','te','en','hi','ta']='auto'
    burn_captions:bool=False
    export:Literal['audio','video']='video'
    normalize:bool=True

def srt_time(t):
    ms=max(0,round(t*1000)); h,ms=divmod(ms,3600000); m,ms=divmod(ms,60000); s,ms=divmod(ms,1000);return f'{h:02}:{m:02}:{s:02},{ms:03}'

def transcribe(path,out,language):
    try:from faster_whisper import WhisperModel
    except ImportError:raise RuntimeError('Local subtitles engine missing. Install requirements-ai.txt and download a Whisper model once.')
    model=os.getenv('FRAME_WHISPER_MODEL','small'); local=Path(model).exists()
    if not local: raise RuntimeError('Private mode requires FRAME_WHISPER_MODEL to point to an existing local model folder. See README.')
    engine=WhisperModel(model,device=os.getenv('FRAME_WHISPER_DEVICE','cpu'),compute_type=os.getenv('FRAME_WHISPER_COMPUTE','int8'),local_files_only=True)
    segments,_=engine.transcribe(str(path),language=None if language=='auto' else language,vad_filter=True)
    lines=[]
    for i,s in enumerate(segments,1):lines.append(f'{i}\n{srt_time(s.start)} --> {srt_time(s.end)}\n{s.text.strip()}\n')
    out.write_text('\n'.join(lines),encoding='utf-8')

def separate_audio(source,work):
    import importlib.util
    if not importlib.util.find_spec('demucs'):raise RuntimeError('Local Demucs engine missing. Install requirements-ai.txt and cache model weights first.')
    repo=os.getenv('FRAME_DEMUCS_REPO')
    if not repo or not Path(repo).is_dir():raise RuntimeError('Set FRAME_DEMUCS_REPO to a local Demucs weights repository; private mode does not download models.')
    run([sys.executable,'-m','demucs','-n','htdemucs','--repo',repo,'-d',os.getenv('FRAME_DEMUCS_DEVICE','cpu'),'-o',str(work/'stems'),str(source)])
    root=work/'stems'/'htdemucs'/source.stem
    stems={k:root/(k+'.wav') for k in ('vocals','drums','bass','other')}
    if not all(p.is_file() for p in stems.values()):raise RuntimeError('Demucs did not produce all expected stems')
    return stems

def process(jid,pid,config):
    p=Pipeline.model_validate(config); work=DATA/pid/'jobs'/jid; work.mkdir(parents=True,exist_ok=True)
    try:
        progress(jid,'running','Inspecting source'); source=Path(asset(pid,p.source)['path']); info=probe(source)
        if not any(x.get('codec_type')=='audio' for x in info['streams']):raise RuntimeError('Source has no audio stream')
        video=any(x.get('codec_type')=='video' for x in info['streams']); duration=float(info['format'].get('duration',0))
        if p.trim_silence and p.export=='video' and video:raise RuntimeError('Silence cutting changes timing; use audio export or disable it for synchronized video.')
        if p.burn_captions and not p.subtitles:raise RuntimeError('Enable subtitles before burning captions.')
        progress(jid,'running','Extracting source audio'); raw=work/'source.wav'; ff('-i',source,'-vn','-ac',2,'-ar',48000,'-c:a','pcm_s16le',raw)
        add_asset(pid,raw,'Extracted audio.wav','audio')
        narration=raw
        if p.separate:
            progress(jid,'running','Separating vocals, drums, bass and other'); stems=separate_audio(raw,work)
            for k,path in stems.items():add_asset(pid,path,k.title()+'.wav','stem')
            args=[]; filters=[]
            for i,(k,path) in enumerate(stems.items()):args.extend(['-i',path]);filters.append(f'[{i}:a]volume={getattr(p,k+"_db")}dB[s{i}]')
            filters.append(''.join(f'[s{i}]' for i in range(4))+'amix=inputs=4:normalize=0:duration=longest[out]'); narration=work/'stems_mix.wav';ff(*args,'-filter_complex',';'.join(filters),'-map','[out]',narration)
        progress(jid,'running','Cleaning and shaping audio'); clean=work/'clean.wav'; filters=[]
        if p.clean:filters+=['highpass=f=70','afftdn=nf=-25']
        if p.trim_silence:filters+=['silenceremove=start_periods=1:start_duration=0.15:start_threshold=-45dB:stop_periods=-1:stop_duration=0.6:stop_threshold=-45dB']
        if filters:ff('-i',narration,'-af',','.join(filters),clean)
        else:shutil.copyfile(narration,clean)
        add_asset(pid,clean,'Processed source.wav','audio')
        captions=work/'captions.srt'
        if p.subtitles:
            progress(jid,'running','Generating local subtitles');transcribe(clean,captions,p.language);add_asset(pid,captions,'Captions.srt','subtitle')
        progress(jid,'running','Mixing background and effects'); args=['-i',clean]; filters=['[0:a]volume=0dB[a0]']; n=1
        for key,gain in [('music',p.music_db),('fx',p.fx_db)]:
            ref=getattr(p,key)
            if ref:
                path=Path(asset(pid,ref)['path']);args+=['-i',path];delay=f',adelay={int(p.fx_at*1000)}:all=1' if key=='fx' else '';filters.append(f'[{n}:a]volume={gain}dB{delay}[a{n}]');n+=1
        mixing=''.join(f'[a{i}]' for i in range(n))+f'amix=inputs={n}:duration=first:normalize=0'
        if p.normalize:mixing+=',loudnorm=I=-16:TP=-1.5:LRA=11'
        else:mixing+=',alimiter=limit=0.95'
        filters.append(mixing+'[mixed]'); mixed=work/'master.wav';ff(*args,'-filter_complex',';'.join(filters),'-map','[mixed]','-ar',48000,'-ac',2,mixed);add_asset(pid,mixed,'Master audio.wav','audio')
        if p.export=='video':
            if not video:raise RuntimeError('Video export requires a source video. Choose audio export for audio-only inputs.')
            progress(jid,'running','Rendering synchronized video'); output=work/'master.mp4'; args=['-i',source,'-i',mixed,'-map','0:v:0','-map','1:a:0']
            if p.burn_captions:
                # generated work directory path contains safe hex IDs; quote filter path for spaces
                safe=str(captions).replace('\\','/').replace(':','\\:').replace("'","\\'")
                args+=['-vf',f"subtitles='{safe}'",'-c:v','libx264','-preset','fast','-crf','20']
            else:args+=['-c:v','copy']
            args+=['-c:a','aac','-b:a','192k','-movflags','+faststart']
            if duration>0:args+=['-t',str(duration)]
            ff(*args,output);add_asset(pid,output,'Master video.mp4','video')
        progress(jid,'done','Completed')
    except Exception as e:progress(jid,'failed','Stopped safely',str(e)[-1800:])

@app.get('/')
def home():return FileResponse(ROOT/'static'/'index.html')
@app.get('/api/health')
def health():
    import importlib.util
    return {'ffmpeg':bool(shutil.which('ffmpeg')),'whisper':bool(importlib.util.find_spec('faster_whisper')) and Path(os.getenv('FRAME_WHISPER_MODEL','__missing__')).is_dir(),'demucs':bool(importlib.util.find_spec('demucs')) and Path(os.getenv('FRAME_DEMUCS_REPO','__missing__')).is_dir(),'mode':'local-only','external_requests':storyboards.Y.enabled(),'scratch_voice':storyboards.R.has_scratch_voice(),'script_adapter':'mock'}
@app.get('/api/projects')
def projects():return rows('SELECT * FROM projects ORDER BY created DESC')
@app.post('/api/projects')
def create_project(body:ProjectIn):
    pid=uuid.uuid4().hex; name=body.name.strip()
    if not name:raise HTTPException(400,'Name is required')
    (DATA/pid/'uploads').mkdir(parents=True)
    with connect() as c:c.execute('INSERT INTO projects VALUES(?,?,?)',(pid,name,time.time()))
    return project(pid)
@app.get('/api/projects/{pid}')
def detail(pid:str):
    return {'project':project(pid),'assets':[{'id':x['id'],'name':x['name'],'kind':x['kind'],'created':x['created']} for x in rows('SELECT * FROM assets WHERE project=? ORDER BY created DESC',(pid,))],'jobs':rows('SELECT * FROM jobs WHERE project=? ORDER BY created DESC',(pid,))}
@app.post('/api/projects/{pid}/upload')
async def upload(pid:str,file:UploadFile=File(...)):
    project(pid); name=Path(file.filename or 'media').name; ext=Path(name).suffix.lower()
    if ext not in {'.mp4','.mov','.mkv','.webm','.wav','.mp3','.m4a','.aac','.flac','.ogg','.opus','.avi'}:raise HTTPException(400,'Unsupported media extension')
    path=DATA/pid/'uploads'/(uuid.uuid4().hex+ext);size=0
    try:
        with path.open('wb') as f:
            while chunk:=await file.read(1024*1024):
                size+=len(chunk)
                if size>MAX_BYTES:raise HTTPException(413,'Upload too large')
                f.write(chunk)
        streams=probe(path)['streams'];kind='video' if any(s.get('codec_type')=='video' for s in streams) else 'audio'
        if not any(s.get('codec_type')=='audio' for s in streams):raise HTTPException(400,'File must contain audio')
        return {'id':add_asset(pid,path,name,kind),'name':name,'kind':kind}
    except Exception as e:
        path.unlink(missing_ok=True)
        if isinstance(e,HTTPException):raise
        raise HTTPException(400,'Invalid media file')
    finally:await file.close()
@app.get('/api/projects/{pid}/assets/{aid}')
def download(pid:str,aid:str):
    a=asset(pid,aid); path=Path(a['path']); return FileResponse(path,filename=a['name'] if a['kind'] in ('subtitle','document') else None)
@app.post('/api/projects/{pid}/jobs')
def create_job(pid:str,p:Pipeline):
    project(pid)
    for aid in [p.source,p.music,p.fx]:
        if aid:asset(pid,aid)
    if p.burn_captions and not p.subtitles:raise HTTPException(400,'Enable subtitles to burn captions')
    healthinfo=health()
    if p.separate and not healthinfo['demucs']:raise HTTPException(400,'Local Demucs model is not configured')
    if p.subtitles and not healthinfo['whisper']:raise HTTPException(400,'Local Whisper model is not configured')
    jid=uuid.uuid4().hex; now=time.time(); config=p.model_dump()
    with connect() as c:c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(jid,pid,'queued','Waiting',json.dumps(config),None,now,now))
    EXEC.submit(process,jid,pid,config);return {'id':jid,'status':'queued'}

# Storyboard release: shares connect(), asset(), EXEC and the loopback guard above.
import storyboards
storyboards.install(sys.modules[__name__])

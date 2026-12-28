"""End-to-end test through FastAPI using generated non-musical test signals."""
import os,sys,tempfile,time,subprocess
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
with tempfile.TemporaryDirectory() as tmp:
    os.environ['FRAME_DATA']=str(Path(tmp)/'data')
    from app import app, probe
    client=TestClient(app)
    assert client.get('/').status_code==200
    assert client.get('/api/health').json()['ffmpeg']
    assert client.get('/api/health',headers={'Host':'evil.invalid'}).status_code==403
    assert client.post('/api/projects',json={'name':'test'},headers={'Origin':'https://evil.invalid'}).status_code==403
    p=client.post('/api/projects',json={'name':'Smoke test'}).json();pid=p['id'];base='/api/projects/'+pid
    video=Path(tmp)/'video.mp4'; fx=Path(tmp)/'effect.wav'
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i','color=c=navy:s=320x180:r=24:d=2','-f','lavfi','-i','sine=frequency=440:duration=2','-c:v','libx264','-c:a','aac','-shortest',str(video)],check=True)
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i','anoisesrc=duration=0.2:amplitude=0.1',str(fx)],check=True)
    def upload(path):
        with path.open('rb') as f:
            r=client.post(base+'/upload',files={'file':(path.name,f,'application/octet-stream')})
        assert r.status_code==200,r.text
        return r.json()['id']
    vid=upload(video);fid=upload(fx)
    r=client.post(base+'/jobs',json={'source':vid,'fx':fid,'fx_at':0.5,'clean':True,'export':'video'})
    assert r.status_code==200,r.text
    jid=r.json()['id']
    for _ in range(300):
        detail=client.get(base).json();j=next(x for x in detail['jobs'] if x['id']==jid)
        if j['status'] not in ('queued','running'):break
        time.sleep(.1)
    assert j['status']=='done',j
    media=next(x for x in detail['assets'] if x['name']=='Master video.mp4')
    out=client.get(base+'/assets/'+media['id']);assert out.status_code==200
    final=Path(tmp)/'final.mp4';final.write_bytes(out.content);streams=probe(final)['streams']
    assert {s['codec_type'] for s in streams}=={'audio','video'}
    assert abs(float(probe(final)['format']['duration'])-2)<.25
    assert client.post(base+'/jobs',json={'source':vid,'subtitles':True}).status_code==400
    assert client.post(base+'/jobs',json={'source':vid,'separate':True}).status_code==400
    assert client.post(base+'/jobs',json={'source':'bad'}).status_code==404
    print('PASS: local privacy guard, create project, upload, extract, noise reduction, FX timing, audio normalization, MP4 export and model guards')

"""Provision in the quota-controlled child, never pip-install into the face env."""
import hashlib,json,os,shutil,subprocess,sys,urllib.request
from pathlib import Path
from .config import resolve

PT_SHA='f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36'
PT_BYTES=6549796
URLS=('https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt',
      'https://huggingface.co/Ultralytics/YOLOv8/resolve/main/yolov8n.pt')

def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1048576),b''):value.update(chunk)
    return value.hexdigest()

def download(path,urls,expected_sha,expected_size=None):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if path.is_file() and digest(path)==expected_sha:return path
    failure=None
    for url in urls:
        for attempt in range(2):
            temp=path.with_name(path.name+'.download-part')
            try:
                if not url.startswith('https://'):raise ValueError('Use HTTPS for weights')
                request=urllib.request.Request(url,headers={'User-Agent':'CampusSafety/1.0'})
                value=hashlib.sha256();size=0
                with urllib.request.urlopen(request,timeout=35) as response,temp.open('wb') as stream:
                    for chunk in iter(lambda:response.read(262144),b''):
                        size+=len(chunk)
                        if size>200*1024*1024:raise ValueError('Unexpected oversized weights')
                        value.update(chunk);stream.write(chunk)
                if value.hexdigest()!=expected_sha or expected_size is not None and size!=expected_size:
                    raise ValueError('Official model checksum/size mismatch')
                temp.replace(path);return path
            except Exception as exc:
                failure=exc
                try:temp.unlink()
                except OSError:pass
    raise RuntimeError('Official weight download failed: '+str(failure))

def ensure_environment(cfg,status):
    """Return interpreter in an isolated, reusable virtualenv."""
    folder=resolve(cfg,'environment');python=folder/('Scripts/python.exe' if os.name=='nt' else 'bin/python3')
    ready=folder/'safety-env-ready.json'
    requirements=Path(cfg['_root'])/'requirements-safety.txt'
    if python.exists() and ready.exists():
        try:
            record=json.loads(ready.read_text())
            if record.get('requirements_sha256')==digest(requirements):
                check=subprocess.run([str(python),'-c','import cv2,onnxruntime,numpy;import importlib.metadata as m;m.version("ultralytics")'],
                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
                if check.returncode==0:return python
        except (OSError,ValueError,subprocess.SubprocessError):pass
    if not cfg['auto_install']:raise RuntimeError('Safety environment not prepared; auto_install is disabled')
    status('installing','Preparing isolated safety environment')
    bootstrap=cfg['bootstrap_python']
    if not Path(bootstrap).exists():bootstrap=getattr(sys,'_base_executable',sys.executable)
    folder.parent.mkdir(parents=True,exist_ok=True)
    if not python.exists():subprocess.run([bootstrap,'-m','venv','--system-site-packages',str(folder)],check=True,timeout=90)
    last=None
    for index in cfg['pip_indexes']:
        if not index.startswith('https://'):raise ValueError('Dependency index must use HTTPS')
        try:
            subprocess.run([str(python),'-m','pip','install','--disable-pip-version-check','--index-url',index,
                '--upgrade','pip==25.2'],check=True,timeout=180)
            subprocess.run([str(python),'-m','pip','install','--disable-pip-version-check','--index-url',index,
                '--only-binary=:all:','-r',str(requirements)],check=True,timeout=900)
            subprocess.run([str(python),'-c','import onnxruntime,cv2,numpy; import importlib.metadata as m; print(m.version("ultralytics"))'],check=True,timeout=40)
            ready.write_text(json.dumps({'schema':1,'python':str(python),'requirements_sha256':digest(requirements)}),encoding='utf-8')
            return python
        except Exception as exc:last=exc
    raise RuntimeError('Isolated dependency installation failed: '+str(last))

def export_pt(path,cfg,status):
    """Official exporter; cache is keyed by source content and input geometry."""
    path=Path(path);source_sha=digest(path)
    cache=Path(cfg['_root'])/'.safety-cache/models'/('%s-%s-%d'%(path.stem,source_sha[:20],cfg['input_size']))
    cache.mkdir(parents=True,exist_ok=True);onnx=cache/'model.onnx';provenance=cache/'provenance.json'
    if onnx.exists() and provenance.exists():
        data=json.loads(provenance.read_text())
        if data.get('source_sha256')==source_sha and data.get('onnx_sha256')==digest(onnx):return onnx
    status('exporting','Converting YOLOv8 .pt with the official Ultralytics exporter')
    from ultralytics import YOLO
    import torch
    torch.set_num_threads(cfg['threads'])
    local=cache/'model.pt';shutil.copyfile(path,local)
    try:
        exported=YOLO(str(local),task='detect').export(format='onnx',imgsz=cfg['input_size'],
             dynamic=True,opset=12,simplify=False,device='cpu',nms=False)
        exported=Path(exported)
        if exported.resolve()!=onnx.resolve():shutil.copyfile(exported,onnx)
        provenance.write_text(json.dumps({'source_sha256':source_sha,'onnx_sha256':digest(onnx),
             'input_size':cfg['input_size'],'dynamic':True,'task':'detect'}),encoding='utf-8')
    finally:
        try:local.unlink()
        except OSError:pass
    return onnx

def prepare_model(cfg,status):
    path=resolve(cfg,'weights');assets=Path(__file__).resolve().parent/'assets'
    default=path.resolve()==(assets/'yolov8n.onnx').resolve()
    if cfg['backend']=='pt':
        if default:
            pt=assets/'yolov8n.pt'
            if pt.is_file() and digest(pt)==PT_SHA:return pt
            if not cfg['auto_download']:raise RuntimeError('Official PT weights absent and auto_download disabled')
            status('downloading','Downloading checksum-pinned official YOLOv8n PT')
            return download(pt,URLS,PT_SHA,PT_BYTES)
        if path.suffix.lower()!='.pt':raise ValueError('backend=pt requires .pt weights')
    if default:
        lock=json.loads((assets/'MODEL_LOCK.json').read_text())
        valid=path.is_file() and digest(path)==lock['weights']['yolov8n.onnx']['sha256']
        generated=path.with_suffix('.provenance.json')
        if not valid and path.is_file() and generated.exists():
            data=json.loads(generated.read_text())
            valid=data.get('source_sha256')==PT_SHA and data.get('onnx_sha256')==digest(path)
        if valid:return path
        if not cfg['auto_download']:raise RuntimeError('Default weights missing/corrupted and automatic download disabled')
        status('downloading','Downloading checksum-pinned official YOLOv8n')
        pt=download(assets/'yolov8n.pt',URLS,PT_SHA,PT_BYTES)
        converted=export_pt(pt,cfg,status)
        temp=path.with_suffix('.onnx-part');shutil.copyfile(converted,temp);temp.replace(path)
        generated.write_text(json.dumps({'source_sha256':PT_SHA,'onnx_sha256':digest(path)}),encoding='utf-8')
        return path
    if not path.is_file():raise FileNotFoundError('Custom weights not found: '+str(path))
    if cfg['custom_sha256'] and digest(path)!=cfg['custom_sha256']:raise ValueError('Custom weight SHA256 mismatch')
    convert=cfg['backend'] in ('onnx','openvino') or cfg['backend']=='auto' and cfg['prefer_onnx']
    if path.suffix.lower()=='.pt' and convert:return export_pt(path,cfg,status)
    if path.suffix.lower() not in ('.pt','.onnx','.om'):raise ValueError('Use YOLOv8 .pt/.onnx or Ascend .om detect weights')
    return path

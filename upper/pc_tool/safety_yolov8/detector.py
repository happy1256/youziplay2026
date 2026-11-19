"""YOLOv8 detect ONNX/PT backends, no dependency on face recognition code."""
import ast,json,logging,os,platform,time
from pathlib import Path
import cv2
import numpy as np

def letterbox(frame,size):
    h,w=frame.shape[:2];th,tw=size
    ratio=min(tw/w,th/h);nw,nh=max(1,round(w*ratio)),max(1,round(h*ratio))
    left=round((tw-nw)/2-.1);top=round((th-nh)/2-.1)
    image=cv2.resize(frame,(nw,nh),interpolation=cv2.INTER_LINEAR)
    image=cv2.copyMakeBorder(image,top,th-nh-top,left,tw-nw-left,cv2.BORDER_CONSTANT,value=(114,114,114))
    return image,ratio,left,top

def class_nms(boxes,scores,ids,threshold,max_detections):
    order=np.argsort(-scores,kind='stable');keep=[]
    while order.size and len(keep)<max_detections:
        i=int(order[0]);keep.append(i);rest=order[1:]
        if not len(rest):break
        inter=np.maximum(0,np.minimum(boxes[i,2:],boxes[rest,2:])-np.maximum(boxes[i,:2],boxes[rest,:2])).prod(axis=1)
        a=np.maximum(0,boxes[i,2:]-boxes[i,:2]).prod();b=np.maximum(0,boxes[rest,2:]-boxes[rest,:2]).prod(axis=1)
        overlap=inter/np.maximum(a+b-inter,1e-12)
        order=rest[(ids[rest]!=ids[i])|(overlap<=threshold)]
    return keep

def decode(raw,names,classes,original_shape,ratio,left,top,cfg,embedded_nms=False):
    output=np.asarray(raw)
    if output.ndim==3 and output.shape[0]==1:output=output[0]
    if output.ndim!=2:raise ValueError('Expected a YOLOv8 detect tensor')
    nc=len(names)
    if embedded_nms:
        if output.shape[-1]!=6:raise ValueError('Unsupported embedded NMS output')
        boxes=output[:,:4].astype(np.float32,copy=True);scores=output[:,4];ids=output[:,5].astype(np.int64)
    else:
        if output.shape[0]==4+nc:output=output.T
        elif output.shape[1]!=4+nc:raise ValueError('ONNX class count/layout differs from its names metadata; need YOLOv8 detect export')
        if output.shape[0]>100000:raise ValueError('Unexpected excessive output candidates')
        ids=output[:,4:].argmax(axis=1);scores=output[np.arange(len(output)),4+ids]
        boxes=output[:,:4].astype(np.float32,copy=True)
        boxes[:,:2]-=boxes[:,2:]/2;boxes[:,2:]+=boxes[:,:2]
    thresholds=np.array([float(classes.get(int(key),{}).get('min_confidence',cfg['confidence'])) for key in ids])
    floors=np.array([float(classes.get(int(key),{}).get('review_low') or threshold)
                     for key,threshold in zip(ids,thresholds)])
    valid=np.isfinite(boxes).all(axis=1)&np.isfinite(scores)&(scores>=floors)&(scores<=1.)&np.isin(ids,list(classes))
    boxes=boxes[valid];scores=scores[valid];ids=ids[valid]
    if not len(boxes):return []
    if len(boxes)>cfg['candidate_limit']:
        chosen=np.argsort(-scores)[:cfg['candidate_limit']];boxes,scores,ids=boxes[chosen],scores[chosen],ids[chosen]
    boxes[:,[0,2]]=(boxes[:,[0,2]]-left)/ratio;boxes[:,[1,3]]=(boxes[:,[1,3]]-top)/ratio
    h,w=original_shape[:2];boxes[:,[0,2]]=np.clip(boxes[:,[0,2]],0,w);boxes[:,[1,3]]=np.clip(boxes[:,[1,3]],0,h)
    valid=(boxes[:,2]>boxes[:,0])&(boxes[:,3]>boxes[:,1]);boxes,scores,ids=boxes[valid],scores[valid],ids[valid]
    keep=class_nms(boxes,scores,ids,cfg['nms_iou'],cfg['max_detections'])
    return [dict(class_id=int(ids[i]),class_name=str(names[int(ids[i])]),
        display_name=classes[int(ids[i])]['display_name'],confidence=float(scores[i]),
        review=bool(scores[i]<float(classes[int(ids[i])].get('min_confidence',cfg['confidence']))),
        box=[float(v) for v in boxes[i]]) for i in keep]

def validate_classes(names,classes,strict=True):
    names={int(k):str(v) for k,v in names.items()} if isinstance(names,dict) else dict(enumerate(names))
    if set(names)!=set(range(len(names))):raise ValueError('Class metadata must use contiguous IDs')
    for key,row in classes.items():
        if key not in names:raise ValueError('Risk class ID is absent from trained model')
        if strict and names[key]!=row['model_name']:
            raise ValueError('Class file does not match trained model labels; renaming does not train a new detector')
    return names

class OnnxDetector:
    def __init__(self,path,cfg,classes):
        import onnxruntime as ort
        options=ort.SessionOptions();options.intra_op_num_threads=cfg['threads'];options.inter_op_num_threads=1
        options.execution_mode=ort.ExecutionMode.ORT_SEQUENTIAL
        options.add_session_config_entry('session.intra_op.allow_spinning','0')
        options.add_session_config_entry('session.inter_op.allow_spinning','0')
        providers=['CPUExecutionProvider']
        if (cfg['allow_openvino'] or cfg['backend']=='openvino') and platform.machine().lower() in ('x86_64','amd64') and 'OpenVINOExecutionProvider' in ort.get_available_providers():
            providers=[('OpenVINOExecutionProvider',{'device_type':'CPU','num_of_threads':str(cfg['threads'])}),'CPUExecutionProvider']
        try:self.session=ort.InferenceSession(str(path),sess_options=options,providers=providers)
        except Exception:
            if providers==['CPUExecutionProvider']:raise
            logging.getLogger('guard.safety').exception('OpenVINO unavailable; falling back to bounded ORT CPU')
            self.session=ort.InferenceSession(str(path),sess_options=options,providers=['CPUExecutionProvider'])
        meta=self.session.get_modelmeta().custom_metadata_map
        if meta.get('task','detect')!='detect':raise ValueError('Only detect weights are supported, not pose/segment/OBB')
        if 'names' not in meta:raise ValueError('ONNX needs Ultralytics names metadata; use the provided exporter')
        self.names=validate_classes(ast.literal_eval(meta['names']),classes,cfg['strict_class_mapping'])
        arguments=ast.literal_eval(meta.get('args','{}'));self.embedded_nms=bool(arguments.get('nms',False))
        inputs=self.session.get_inputs()
        if len(inputs)!=1 or len(inputs[0].shape)!=4:raise ValueError('Need one NCHW image input')
        self.input=inputs[0]
        if self.input.shape[1]!=3:raise ValueError('Need three-channel NCHW input')
        self.size=tuple(int(x) if isinstance(x,int) and x>0 else cfg['input_size'] for x in self.input.shape[2:])
        if max(self.size)>1280 or min(self.size)<160:raise ValueError('Input size outside safe memory range')
        if self.input.type not in ('tensor(float16)','tensor(float)'):raise ValueError('Use float32/float16 ONNX export')
        self.dtype=np.float16 if self.input.type=='tensor(float16)' else np.float32
        self.cfg=cfg;self.classes=classes;self.providers=self.session.get_providers()
        cv2.setNumThreads(cfg['opencv_threads'])

    def predict(self,frame):
        image,ratio,left,top=letterbox(frame,self.size)
        tensor=np.ascontiguousarray(image[:,:,::-1].transpose(2,0,1)[None],dtype=self.dtype)/255.
        outputs=self.session.run(None,{self.input.name:tensor})
        if len(outputs)!=1:raise ValueError('Need a detect model with one prediction output')
        result=decode(outputs[0],self.names,self.classes,frame.shape,ratio,left,top,self.cfg,self.embedded_nms)
        del image,tensor,outputs
        return result

class OmDetector:
    """Ascend 310B NPU backend (.om via ais_bench). Reuses the ONNX preprocessing/NMS."""

    def __init__(self,path,cfg,classes):
        from .provision import digest
        expected=cfg.get('custom_sha256','')
        if not expected:raise ValueError('OM model SHA256 is not pinned: set custom_sha256 and MODEL_LOCK.json')
        actual=digest(path)
        if actual!=expected:
            raise ValueError('OM model SHA256 mismatch; refusing to load '+str(path))
        lock=Path(path).parent/'MODEL_LOCK.json'
        if lock.is_file():
            entry=json.loads(lock.read_text(encoding='utf-8')).get('weights',{}).get(Path(path).name)
            if entry is None or entry.get('sha256')!=actual:
                raise ValueError('OM MODEL_LOCK.json SHA256 mismatch; refusing to load model')
        from .cann import cann_env
        os.environ.update(cann_env(os.environ))  # best effort; spawner also injects CANN env
        from ais_bench.infer.interface import InferSession
        self.cfg=cfg
        self.classes=classes
        self.session=InferSession(device_id=int(cfg.get('om_device_id') or 0),
                                  model_path=str(path))
        self.names=validate_classes(self._load_names(cfg,path),classes,cfg['strict_class_mapping'])
        size=int(cfg.get('input_size') or 640)
        self.size=(size,size)
        self.providers=['Ascend NPU']
        cv2.setNumThreads(cfg['opencv_threads'])

    @staticmethod
    def _load_names(cfg,path):
        root=Path(cfg.get('_root') or '.')
        candidates=[]
        labels=cfg.get('labels_file') or ''
        if labels:
            candidates.append(root/labels)
        candidates.append(Path(path).with_suffix('.labels.txt'))
        candidates.append(Path(path).parent/'labels_wpn.txt')
        candidates.append(Path(path).parent/'labels.txt')
        for candidate in candidates:
            if candidate.is_file():
                names=[ln.strip() for ln in candidate.read_text(encoding='utf-8').splitlines() if ln.strip()]
                if names:
                    return dict(enumerate(names))
        raise ValueError('OM model needs a labels file; set labels_file in safety_yolov8.json')

    def predict(self,frame):
        image,ratio,left,top=letterbox(frame,self.size)
        tensor=np.ascontiguousarray(image[:,:,::-1].transpose(2,0,1)[None],dtype=np.float32)/255.
        outs=self.session.infer([tensor])
        raw=outs[0] if isinstance(outs,(list,tuple)) else outs
        result=decode(raw,self.names,self.classes,frame.shape,ratio,left,top,self.cfg)
        del image,tensor,outs,raw
        return result


class PtDetector:
    def __init__(self,path,cfg,classes):
        import torch
        torch.set_num_threads(cfg['threads']);torch.set_num_interop_threads(1)
        from ultralytics import YOLO
        self.model=YOLO(str(path),task='detect');self.cfg=cfg;self.classes=classes
        if self.model.task!='detect':raise ValueError('Only YOLOv8 detect checkpoints are supported')
        self.network=self.model.model.to('cpu').float().eval()
        self.names=validate_classes(self.model.names,classes,cfg['strict_class_mapping'])
        self.size=(cfg['input_size'],cfg['input_size']);self.providers=['PyTorch CPU']
        cv2.setNumThreads(cfg['opencv_threads'])

    def predict(self,frame):
        import torch
        # The official YOLOv8 network is unchanged. Reuse the ONNX path's tested
        # preprocessing/NMS instead of depending on optional compiled torchvision
        # NMS operators, which are frequently mismatched on ARM installations.
        image,ratio,left,top=letterbox(frame,self.size)
        array=np.ascontiguousarray(image[:,:,::-1].transpose(2,0,1)[None],dtype=np.float32)/255.
        tensor=torch.from_numpy(array)
        with torch.inference_mode():raw=self.network(tensor)
        prediction=raw[0] if isinstance(raw,(tuple,list)) else raw
        result=decode(prediction.detach().cpu().numpy(),self.names,self.classes,
                      frame.shape,ratio,left,top,self.cfg)
        del image,array,tensor,raw,prediction
        return result

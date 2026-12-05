"""In-app person and recognition-photo viewer; does not depend on xdg-open."""
import threading
import tkinter as tk
from tkinter import ttk


class FaceDetailsWindow(tk.Toplevel):
    def __init__(self,app,kind,identifier):
        super().__init__(app.root)
        self.app=app;self.kind=kind;self.identifier=identifier
        self._alive=True;self._generation=0;self._loading=False;self._images=[];self._photo=None
        self.title('人脸与识别记录详情');self.geometry('1000x620');self.minsize(860,480)
        self.transient(app.root);self.protocol('WM_DELETE_WINDOW',self.close)
        self.columnconfigure(0,weight=3);self.columnconfigure(1,weight=2);self.rowconfigure(1,weight=1)
        self.heading=ttk.Label(self,text='正在读取详情…',font=('TkDefaultFont',14))
        self.heading.grid(row=0,column=0,columnspan=2,sticky='w',padx=14,pady=10)
        image_box=ttk.LabelFrame(self,text='照片',padding=8)
        image_box.grid(row=1,column=0,sticky='nsew',padx=(12,6));image_box.columnconfigure(0,weight=1);image_box.rowconfigure(1,weight=1)
        self.image_choice=ttk.Combobox(image_box,state='disabled')
        self.image_choice.grid(row=0,column=0,sticky='ew');self.image_choice.bind('<<ComboboxSelected>>',lambda event:self.show_image())
        self.image_label=ttk.Label(image_box,text='正在读取照片…',anchor='center')
        self.image_label.grid(row=1,column=0,sticky='nsew',pady=8)
        info=ttk.LabelFrame(self,text='资料与识别信息',padding=8)
        info.grid(row=1,column=1,sticky='nsew',padx=(6,12));info.rowconfigure(0,weight=1);info.columnconfigure(0,weight=1)
        self.metadata=tk.Text(info,wrap='word',state='disabled',width=35,height=14)
        self.metadata.grid(row=0,column=0,sticky='nsew')
        scrollbar=ttk.Scrollbar(info,command=self.metadata.yview);scrollbar.grid(row=0,column=1,sticky='ns')
        self.metadata.configure(yscrollcommand=scrollbar.set)
        bar=ttk.Frame(self);bar.grid(row=2,column=0,columnspan=2,sticky='ew',padx=12,pady=10)
        self.status=ttk.Label(bar,text='',wraplength=700);self.status.pack(side='left',fill='x',expand=True)
        ttk.Button(bar,text='刷新资料',command=self.reload).pack(side='left',padx=6)
        ttk.Button(bar,text='关闭',command=self.close).pack(side='left')
        self.reload()

    def reload(self):
        if self._loading or not self._alive:return
        self._loading=True;self._generation+=1;generation=self._generation
        self.status.configure(text='正在读取…')
        def run():
            try:
                from app.services.face_details import FaceDetailsService,prepare_detail_images
                service=FaceDetailsService(self.app.data.store.path,self.app.config.output_dir())
                result=service.load(self.kind,self.identifier)
                try:images=prepare_detail_images(result,self.app.config.output_dir())
                except ImportError:images=[dict(label='照片',image=None,error='未安装Pillow，暂无法显示照片')]
                if not self.app.post(lambda:self._loaded(generation,result,images,None),critical=True):self._loading=False
            except Exception as exc:
                if not self.app.post(lambda error=str(exc):self._loaded(generation,None,[],error),critical=True):self._loading=False
        threading.Thread(target=run,name='face-details',daemon=True).start()

    def _loaded(self,generation,result,images,error):
        if not self._alive or generation!=self._generation:return
        self._loading=False
        if error:
            self.heading.configure(text='详情暂不可用');self.status.configure(text=error)
            self.image_label.configure(image='',text='请检查记录或照片是否存在');return
        self.heading.configure(text=result['title'])
        self.metadata.configure(state='normal');self.metadata.delete('1.0','end')
        self.metadata.insert('end','\n\n'.join('%s：%s'%(label,value) for label,value in result['fields']))
        self.metadata.configure(state='disabled');self._images=images
        self.image_choice.configure(values=[item['label'] for item in images],state='readonly' if images else 'disabled')
        if images:self.image_choice.current(0);self.show_image()
        else:self._photo=None;self.image_label.configure(image='',text='这条记录没有保存照片')
        self.status.configure(text='可选择并复制右侧资料文字；缺失照片不影响查看资料。')

    def show_image(self):
        index=self.image_choice.current()
        if not 0<=index<len(self._images):return
        item=self._images[index]
        if item.get('image') is None:
            self._photo=None;self.image_label.configure(image='',text=item.get('error') or '照片不可用');return
        from PIL import ImageTk
        self._photo=ImageTk.PhotoImage(item['image'],master=self)
        self.image_label.configure(image=self._photo,text='')

    def close(self):
        self._alive=False;self._generation+=1;self._photo=None;self.destroy()


def show_face_details(app,kind,identifier):
    return FaceDetailsWindow(app,kind,identifier)

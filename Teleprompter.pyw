"""Teleprompter local, sem bibliotecas externas. Python 3 + Tkinter."""
import ctypes
from bisect import bisect_right
from ctypes import wintypes
import json
import math
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter import font as tkfont

BASE = Path(__file__).resolve().parent
SCRIPT_PATH = BASE / 'roteiro.txt'
LEGACY_PATH = BASE / 'roteiro.json'
FOLLOW_CONFIG = BASE / 'configuracoes.json'
BG = '#10151d'
PANEL = '#1c2531'
FG = '#f4f5f7'
MUTED = '#b8c6d8'
ACCENT = '#8dd8da'


def script_to_text(parts):
    return '\n\n'.join('# '+p['titulo']+'\n\n'+p['texto'] for p in parts)+'\n'


def parse_script(text):
    parts=[]; title=None; lines=[]
    def flush():
        body='\n'.join(lines).strip()
        if title is not None or body:
            if not body:
                raise ValueError(f'A seção "{title}" está sem texto.')
            parts.append({'titulo':title or 'Roteiro', 'texto':body})
    for line in text.splitlines():
        if line.startswith('# ') and line[2:].strip():
            flush(); title=line[2:].strip(); lines=[]
        else:
            lines.append(line)
    flush()
    if not parts:raise ValueError('O roteiro está vazio.')
    return parts


def load_script():
    if SCRIPT_PATH.exists():
        return parse_script(SCRIPT_PATH.read_text(encoding='utf-8-sig'))
    # Migração opcional de arquivos antigos; o TXT passa a ser a fonte principal.
    if LEGACY_PATH.exists():
        parts=json.loads(LEGACY_PATH.read_text(encoding='utf-8-sig'))
        text=script_to_text(parts)
        parse_script(text)
        SCRIPT_PATH.write_text(text,encoding='utf-8')
        return parse_script(text)
    raise FileNotFoundError('Arquivo roteiro.txt não encontrado na pasta do aplicativo.')


def save_script(text):
    parts=parse_script(text)
    temp=SCRIPT_PATH.with_suffix('.txt.tmp')
    temp.write_text(text,encoding='utf-8')
    temp.replace(SCRIPT_PATH)
    return parts


def capture_affinity(root, enabled):
    if sys.platform != 'win32':
        return False, 'Exclusão disponível somente no Windows 10/11.'
    if sys.getwindowsversion().build < 19041 and enabled:
        return False, 'Requer Windows 10 2004 ou posterior.'
    try:
        u = ctypes.WinDLL('user32', use_last_error=True)
        u.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
        u.GetAncestor.restype = wintypes.HWND
        u.SetWindowDisplayAffinity.argtypes = (wintypes.HWND, wintypes.DWORD)
        u.SetWindowDisplayAffinity.restype = wintypes.BOOL
        u.GetWindowDisplayAffinity.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        u.GetWindowDisplayAffinity.restype = wintypes.BOOL
        root.update_idletasks()
        hwnd = u.GetAncestor(root.winfo_id(), 2)  # GA_ROOT: top-level HWND
        if not hwnd:
            return False, 'Não foi possível localizar a janela.'
        desired = 0x11 if enabled else 0
        if not u.SetWindowDisplayAffinity(hwnd, desired):
            return False, f'Falha ao definir captura (Win32 {ctypes.get_last_error()}).'
        current = wintypes.DWORD()
        if not u.GetWindowDisplayAffinity(hwnd, ctypes.byref(current)) or current.value != desired:
            return False, 'Windows não confirmou a configuração solicitada.'
        return True, ('Exclusão solicitada e confirmada pelo Windows • teste no OBS' if enabled else 'Captura normal • janela poderá aparecer no OBS')
    except Exception as exc:
        return False, f'Falha na configuração de captura: {exc}'


def follow_dimensions(width, height):
    return max(200,min(1600,int(width))), max(90,min(900,int(height)))


def load_follow_dimensions():
    try:
        data=json.loads(FOLLOW_CONFIG.read_text(encoding='utf-8'))
        return follow_dimensions(data['largura_mouse'],data['altura_mouse'])
    except (OSError,ValueError,TypeError,KeyError):
        return 560,240


def save_follow_dimensions(w,h):
    temp=FOLLOW_CONFIG.with_suffix('.tmp')
    temp.write_text(json.dumps({'largura_mouse':w,'altura_mouse':h},indent=2),encoding='utf-8')
    temp.replace(FOLLOW_CONFIG)


def follow_position(px,py,w,h,rect,previous=None,gap=18):
    """Centered below; slide sideways before the bottom edge, then above if needed."""
    l,t,r,b=rect
    def clamp(x,y):
        return max(l,min(x,max(l,r-w))),max(t,min(y,max(t,b-h)))
    cx,cy=clamp(px-w/2,py+gap)
    below=b-py-gap-h
    left_space=px-gap-l-w
    right_space=r-px-gap-w
    sides=[]
    if left_space>=0:sides.append(('left',left_space,px-gap-w))
    if right_space>=0:sides.append(('right',right_space,px+gap))
    # Hysteresis: preserve the previous lateral side while it still fits.
    side=next((v for v in sides if v[0]==previous),None)
    if side is None and sides:side=max(sides,key=lambda v:v[1])
    band=max(50,min(120,h*.40))
    if side and below<band:
        q=max(0.,min(1.,1-below/band))
        q=q*q*(3-2*q) # continuous smoothstep, no sudden flip at the edge
        x,y=clamp(cx+(side[2]-cx)*q,py+gap)
        return round(x),round(y),side[0]
    if below>=0:
        return round(cx),round(cy),side[0] if side else 'below'
    # No lateral space: above is the next best safe target.
    if py-gap-h>=t:
        x,y=clamp(px-w/2,py-gap-h)
        return round(x),round(y),'above'
    # Extremely large window: use the edge with more space, keeping it onscreen.
    y=py-gap-h if py-t>b-py else py+gap
    x,y=clamp(px-w/2,y)
    return round(x),round(y),'above' if py-t>b-py else 'below'


def smooth_follow(current,target,dt,rect,w,h):
    """Time-based interpolation; never leave the monitor work area."""
    l,t,r,b=rect
    alpha=1-math.exp(-max(.001,min(.10,dt))/.075)
    def step(a,z):
        delta=z-a
        return float(z) if abs(delta)<=1.5 else a+delta*alpha
    x=step(current[0],target[0]);y=step(current[1],target[1])
    return max(l,min(x,max(l,r-w))),max(t,min(y,max(t,b-h)))


def pointer_follow(app):
    u=ctypes.WinDLL('user32',use_last_error=True)
    class MONITORINFO(ctypes.Structure):
        _fields_=[('cbSize',wintypes.DWORD),('rcMonitor',wintypes.RECT),('rcWork',wintypes.RECT),('dwFlags',wintypes.DWORD)]
    u.GetCursorPos.argtypes=(ctypes.POINTER(wintypes.POINT),);u.GetCursorPos.restype=wintypes.BOOL
    u.MonitorFromPoint.argtypes=(wintypes.POINT,wintypes.DWORD);u.MonitorFromPoint.restype=wintypes.HANDLE
    u.GetMonitorInfoW.argtypes=(wintypes.HANDLE,ctypes.POINTER(MONITORINFO));u.GetMonitorInfoW.restype=wintypes.BOOL
    u.GetAncestor.argtypes=(wintypes.HWND,wintypes.UINT);u.GetAncestor.restype=wintypes.HWND
    u.GetWindowRect.argtypes=(wintypes.HWND,ctypes.POINTER(wintypes.RECT));u.GetWindowRect.restype=wintypes.BOOL
    u.SetWindowPos.argtypes=(wintypes.HWND,wintypes.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,wintypes.UINT);u.SetWindowPos.restype=wintypes.BOOL
    pt=wintypes.POINT();info=MONITORINFO();info.cbSize=ctypes.sizeof(info)
    hwnd=u.GetAncestor(app.root.winfo_id(),2);wr=wintypes.RECT()
    if not hwnd or not u.GetCursorPos(ctypes.byref(pt)) or not u.GetMonitorInfoW(u.MonitorFromPoint(pt,2),ctypes.byref(info)) or not u.GetWindowRect(hwnd,ctypes.byref(wr)):
        raise OSError(ctypes.get_last_error(),'Não foi possível localizar cursor/monitor/janela')
    work=info.rcWork
    rect=(work.left,work.top,work.right,work.bottom)
    # Fit custom dimensions to the active monitor, and restore them on larger monitors.
    w=min(app.follow_dimensions[0],work.right-work.left)
    h=min(app.follow_dimensions[1],work.bottom-work.top)
    x,y,side=follow_position(pt.x,pt.y,w,h,rect,app.follow_side)
    now=time.monotonic()
    if app.follow_last is None or app.follow_monitor!=rect:
        pos=(float(x),float(y))
    else:
        oldx,oldy,last=app.follow_last
        pos=smooth_follow((oldx,oldy),(x,y),now-last,rect,w,h)
    app.follow_side=side;app.follow_monitor=rect
    app.follow_last=(*pos,now)
    nx,ny=map(round,pos)
    resize=(w,h)!=(wr.right-wr.left,wr.bottom-wr.top)
    if resize or (nx,ny)!=(wr.left,wr.top):
        # SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER (+ NOSIZE if unchanged)
        if not u.SetWindowPos(hwnd,None,nx,ny,w,h,0x0214 if resize else 0x0215):
            raise OSError(ctypes.get_last_error(),'SetWindowPos falhou')



class NativeTray:
    """Owned native notification icon, with all Win32 calls on Hotkeys thread."""
    CALLBACK = 0x8001
    ACTIONS = {1:'restore',2:'visibility',3:'text_mode',4:'toggle',5:'reset',6:'close',7:'global_shortcuts',8:'slower',9:'faster',10:'ink_toggle',11:'follow'}
    def __init__(self,u,events):
        self.u=u; self.events=events; self.hwnd=None; self.added=False
        self.atom=0; self.nid=None
        from ctypes import wintypes as w
        self.shell=ctypes.WinDLL('shell32',use_last_error=True)
        k=ctypes.WinDLL('kernel32',use_last_error=True)
        def sig(dll,name,args,result):
            f=getattr(dll,name); f.argtypes=args; f.restype=result; return f
        H=ctypes.c_void_p; L=ctypes.c_ssize_t; U=ctypes.c_size_t
        proc_type=ctypes.WINFUNCTYPE(L,w.HWND,w.UINT,U,L)
        class WC(ctypes.Structure):
            _fields_=[('style',w.UINT),('lpfnWndProc',proc_type),('cbClsExtra',ctypes.c_int),('cbWndExtra',ctypes.c_int),('hInstance',H),('hIcon',H),('hCursor',H),('hbrBackground',H),('lpszMenuName',w.LPCWSTR),('lpszClassName',w.LPCWSTR)]
        class NID(ctypes.Structure):
            _fields_=[('cbSize',w.DWORD),('hWnd',w.HWND),('uID',w.UINT),('uFlags',w.UINT),('uCallbackMessage',w.UINT),('hIcon',H),('szTip',w.WCHAR*128),('dwState',w.DWORD),('dwStateMask',w.DWORD),('szInfo',w.WCHAR*256),('uVersion',w.UINT),('szInfoTitle',w.WCHAR*64),('dwInfoFlags',w.DWORD),('guidItem',ctypes.c_byte*16),('hBalloonIcon',H)]
        self.notify=sig(self.shell,'Shell_NotifyIconW',[w.DWORD,ctypes.POINTER(NID)],w.BOOL)
        self.defproc=sig(u,'DefWindowProcW',[w.HWND,w.UINT,U,L],L)
        self.destroy=sig(u,'DestroyWindow',[w.HWND],w.BOOL)
        self.unregister=sig(u,'UnregisterClassW',[w.LPCWSTR,H],w.BOOL)
        self.create_menu=sig(u,'CreatePopupMenu',[],H)
        self.append=sig(u,'AppendMenuW',[H,w.UINT,U,w.LPCWSTR],w.BOOL)
        self.destroy_menu=sig(u,'DestroyMenu',[H],w.BOOL)
        self.track=sig(u,'TrackPopupMenu',[H,w.UINT,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,H],w.UINT)
        self.cursor=sig(u,'GetCursorPos',[ctypes.POINTER(w.POINT)],w.BOOL)
        self.foreground=sig(u,'SetForegroundWindow',[w.HWND],w.BOOL)
        self.post=sig(u,'PostMessageW',[w.HWND,w.UINT,U,L],w.BOOL)
        self.taskbar_created=sig(u,'RegisterWindowMessageW',[w.LPCWSTR],w.UINT)('TaskbarCreated')
        self.instance=sig(k,'GetModuleHandleW',[w.LPCWSTR],H)(None)
        import os
        self.name=f'AgendaTeleprompterTray_{os.getpid()}'
        self.callback=proc_type(self.wndproc)
        wc=WC();wc.lpfnWndProc=self.callback;wc.hInstance=self.instance;wc.lpszClassName=self.name
        self.atom=sig(u,'RegisterClassW',[ctypes.POINTER(WC)],w.ATOM if hasattr(w,'ATOM') else w.WORD)(ctypes.byref(wc))
        if not self.atom: raise OSError('RegisterClassW falhou')
        try:
            create=sig(u,'CreateWindowExW',[w.DWORD,w.LPCWSTR,w.LPCWSTR,w.DWORD,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,H,H,H],w.HWND)
            self.hwnd=create(0,self.name,'Agenda+ Tray',0,0,0,0,0,None,None,self.instance,None)
            if not self.hwnd:raise OSError('CreateWindowExW falhou')
            icon=sig(u,'LoadIconW',[H,H],H)(None,ctypes.c_void_p(32512)) # ícone padrão de aplicativo
            self.nid=NID();self.nid.cbSize=ctypes.sizeof(NID);self.nid.hWnd=self.hwnd;self.nid.uID=1;self.nid.uFlags=7;self.nid.uCallbackMessage=self.CALLBACK;self.nid.hIcon=icon;self.nid.szTip='Agenda+ Teleprompter — clique para restaurar'
            self.added=bool(self.notify(0,ctypes.byref(self.nid)))
            if not self.added:raise OSError('Shell_NotifyIconW falhou')
        except Exception:
            self.close();raise
    def wndproc(self,hwnd,msg,wp,lp):
        try:
            if self.taskbar_created and msg==self.taskbar_created and self.nid is not None:
                self.added=bool(self.notify(0,ctypes.byref(self.nid)));self.events.put(('tray',self.added));return 0
            if msg==self.CALLBACK:
                event=lp & 0xffff
                if event==0x0202: self.events.put(('action','restore'))
                elif event in (0x0205,0x007b):self.menu(hwnd)
                return 0
        except Exception:
            pass
        return self.defproc(hwnd,msg,wp,lp)
    def menu(self,hwnd):
        m=self.create_menu()
        if not m:return
        try:
            for ident,label in [(1,'Restaurar controles (Ctrl + Alt + R)'),(2,'Mostrar / esconder roteiro'),(3,'Alternar somente texto (Ctrl + Alt + Z)'),(4,'Rolar / pausar (Ctrl + Alt + X)'),(8,'Diminuir velocidade (Ctrl + Alt + A)'),(9,'Aumentar velocidade (Ctrl + Alt + S)'),(10,'Preto / branco (Ctrl + Alt + C)'),(11,'Seguir mouse (Ctrl + Alt + V)'),(5,'Voltar ao início'),(7,'Alternar atalhos globais'),(6,'Encerrar teleprompter')]:
                self.append(m,0,ident,label)
            pt=wintypes.POINT();self.cursor(ctypes.byref(pt));self.foreground(hwnd)
            cmd=self.track(m,0x100|0x2,pt.x,pt.y,0,hwnd,None)
            if cmd in self.ACTIONS:self.events.put(('action',self.ACTIONS[cmd]))
            self.post(hwnd,0,0,0)
        finally:self.destroy_menu(m)
    def close(self):
        if self.added and self.nid is not None:self.notify(2,ctypes.byref(self.nid));self.added=False
        if self.hwnd:self.destroy(self.hwnd);self.hwnd=None
        if self.atom:self.unregister(self.name,self.instance);self.atom=0


class Hotkeys:
    # Atalhos locais e globais, independentes.
    KEYS = {1:('Z','text_mode'), 2:('X','toggle'), 3:('A','slower'), 4:('S','faster'),5:('C','ink_toggle'),6:('V','follow'),7:('R','restore')}
    LABELS = {'text_mode':'Só texto', 'toggle':'Rolar / pausar', 'slower':'Menos velocidade',
              'faster':'Mais velocidade', 'ink_toggle':'Preto / branco', 'follow':'Seguir mouse','restore':'Restaurar janela'}
    def __init__(self):
        self.events = queue.Queue()
        self.commands = queue.Queue()
        self.stop = threading.Event()
        self.thread = None
        if sys.platform == 'win32':
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
    def run(self):
        registered = []
        u = None
        tray = None
        try:
            u = ctypes.WinDLL('user32', use_last_error=True)
            u.RegisterHotKey.argtypes=(wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
            u.RegisterHotKey.restype=wintypes.BOOL
            u.UnregisterHotKey.argtypes=(wintypes.HWND, ctypes.c_int)
            u.UnregisterHotKey.restype=wintypes.BOOL
            u.PeekMessageW.argtypes=(ctypes.POINTER(wintypes.MSG),wintypes.HWND,wintypes.UINT,wintypes.UINT,wintypes.UINT)
            u.PeekMessageW.restype=wintypes.BOOL
            u.TranslateMessage.argtypes=(ctypes.POINTER(wintypes.MSG),)
            u.DispatchMessageW.argtypes=(ctypes.POINTER(wintypes.MSG),)
            u.DispatchMessageW.restype=ctypes.c_ssize_t
            msg = wintypes.MSG()
            u.PeekMessageW(ctypes.byref(msg),None,0,0,0)
            try:
                tray=NativeTray(u,self.events);self.events.put(('tray',True))
            except Exception:
                self.events.put(('tray',False))
            while not self.stop.is_set():
                try:
                    while True:
                        enable=self.commands.get_nowait()
                        for ident in registered:
                            u.UnregisterHotKey(None,ident)
                        registered=[]
                        failed=[]
                        if enable:
                            for ident,(key,_) in self.KEYS.items():
                                ctypes.set_last_error(0)
                                if u.RegisterHotKey(None,ident,0x4000|0x0002|0x0001,ord(key)):
                                    registered.append(ident)
                                else:
                                    failed.append((key,ctypes.get_last_error()))
                        self.events.put(('global_status',(enable,[self.KEYS[i][0] for i in registered],failed)))
                except queue.Empty:pass
                while u.PeekMessageW(ctypes.byref(msg),None,0,0,1):
                    if msg.message==0x0312 and msg.wParam in registered:
                        self.events.put(('action',self.KEYS[msg.wParam][1]))
                    else:
                        u.TranslateMessage(ctypes.byref(msg));u.DispatchMessageW(ctypes.byref(msg))
                self.stop.wait(.025)
        except Exception as exc:
            self.events.put(('native_error',str(exc)))
            self.events.put(('tray',False))
        finally:
            if tray is not None:tray.close()
            if u is not None:
                for ident in registered:u.UnregisterHotKey(None,ident)
    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=.5)


class App:
    def __init__(self,root,parts):
        self.root=root; self.parts=parts; self.index=0; self.running=False
        self.offset=0.; self.content_h=1; self.last=time.monotonic(); self.alive=True
        self.text_only=False; self.capture_job=None; self.drag_origin=None
        self.capture_ok=False; self.hidden=False; self.tray_ready=False; self.editor=None
        self.following=False; self.follow_geometry=None; self.follow_side=None; self.follow_last=None; self.follow_monitor=None
        self.follow_dimensions=load_follow_dimensions()
        self.follow_width=tk.StringVar(value=str(self.follow_dimensions[0]));self.follow_height=tk.StringVar(value=str(self.follow_dimensions[1]))
        root.title('Agenda+ | Teleprompter v14.0')
        root.configure(bg=BG)
        w=min(1000,root.winfo_screenwidth()-40); h=min(680,root.winfo_screenheight()-100)
        root.geometry(f'{w}x{h}+{max(0,(root.winfo_screenwidth()-w)//2)}+20')
        root.minsize(860,550)
        root.attributes('-topmost',True)
        self.size=tk.IntVar(value=18); self.speed=tk.DoubleVar(value=22)
        self.pin=tk.BooleanVar(value=True); self.exclude=tk.BooleanVar(value=True)
        self.opacity=tk.DoubleVar(value=100); self.opacity_label=tk.StringVar(value='100%')
        self.hide_taskbar=tk.BooleanVar(value=False)
        self.global_shortcuts=tk.BooleanVar(value=sys.platform=='win32')
        self.global_active=set(); self.native_available=True
        self.ink=tk.StringVar(value='Claro')
        self.selection=tk.StringVar(); self.status=tk.StringVar(value='Verificando configuração de captura...')
        self.key_status=tk.StringVar(value='Verificando atalhos globais…')
        self.speed_label=tk.StringVar(value='22 px/s')
        self.speed.trace_add('write',self.update_speed_label)
        self.fnt=tkfont.Font(family='Segoe UI',size=18)
        top=self.top=tk.Frame(root,bg=PANEL); top.pack(fill='x',padx=8,pady=(8,3))
        self.choices=[f'{i+1:02d} · {p["titulo"]}' for i,p in enumerate(parts)]
        self.combo=ttk.Combobox(top,textvariable=self.selection,values=self.choices,state='readonly',width=30)
        self.combo.pack(side='left',fill='x',expand=True,padx=4,pady=5); self.combo.current(0)
        self.combo.bind('<<ComboboxSelected>>',lambda e:self.select(self.combo.current()))
        self.button(top,'◀',lambda:self.change(-1)).pack(side='left',padx=2)
        self.button(top,'▶',lambda:self.change(1)).pack(side='left',padx=2)
        self.play=self.button(top,'Rolar',self.toggle); self.play.pack(side='left',padx=3)
        self.button(top,'Início',self.reset).pack(side='left',padx=2)
        # Controles nativos no modo normal; botões auxiliares só no modo utilitário.
        self.window_controls=tk.Frame(top,bg=PANEL)
        self.button(self.window_controls,'—',self.minimize).pack(side='left',padx=1)
        self.button(self.window_controls,'□',self.toggle_fullscreen).pack(side='left',padx=1)
        self.button(self.window_controls,'×',self.close).pack(side='left',padx=1)
        # Cabeçalho dividido em quatro grupos compactos, alinhados em duas colunas.
        settings=self.settings=tk.Frame(root,bg=BG)
        settings.pack(fill='x',padx=8,pady=(3,3))
        for col in (0,1):settings.columnconfigure(col,weight=1,uniform='settings')
        def group(title,row,col):
            box=tk.LabelFrame(settings,text=title,bg=PANEL,fg=MUTED,font=('Segoe UI',9,'bold'),bd=1,relief='solid',padx=6,pady=4)
            box.grid(row=row,column=col,sticky='nsew',padx=(0,4) if col==0 else (4,0),pady=3)
            return box
        def line(parent):
            bar=tk.Frame(parent,bg=PANEL);bar.pack(fill='x');return bar
        def check(parent,title,var,command):
            return tk.Checkbutton(parent,text=title,variable=var,command=command,bg=PANEL,fg=FG,activebackground=PANEL,activeforeground=FG,selectcolor=BG,font=('Segoe UI',9))
        options=group('Leitura',0,0)
        row=line(options)
        self.button(row,'A−',lambda:self.change_font(-2)).pack(side='left',padx=(0,2))
        self.button(row,'A+',lambda:self.change_font(2)).pack(side='left',padx=2)
        tk.Label(row,text='Velocidade',fg=MUTED,bg=PANEL,font=('Segoe UI',9)).pack(side='left',padx=(7,2))
        self.button(row,'−',lambda:self.change_speed(-5)).pack(side='left')
        ttk.Scale(row,from_=5,to=100,variable=self.speed,length=80).pack(side='left',fill='x',expand=True,padx=2)
        self.button(row,'+',lambda:self.change_speed(5)).pack(side='left')
        tk.Label(row,textvariable=self.speed_label,fg=FG,bg=PANEL,font=('Segoe UI',9),width=7).pack(side='left')
        appearance=group('Aparência',1,0)
        row=line(appearance)
        tk.Label(row,text='Opacidade',fg=MUTED,bg=PANEL,font=('Segoe UI',9)).pack(side='left')
        ttk.Scale(row,from_=10,to=100,variable=self.opacity,length=80,command=self.change_opacity).pack(side='left',fill='x',expand=True,padx=3)
        tk.Label(row,textvariable=self.opacity_label,fg=FG,bg=PANEL,width=5,font=('Segoe UI',9)).pack(side='left')
        colors=ttk.Combobox(row,textvariable=self.ink,values=['Claro','Escuro','Amarelo'],state='readonly',width=7)
        colors.pack(side='left',padx=2); colors.bind('<<ComboboxSelected>>',lambda e:self.change_ink())
        self.button(row,'Preto / branco',self.toggle_ink).pack(side='left',padx=(3,0))
        modes=group('Começar',0,1)
        row=line(modes)
        self.button(row,'Só texto',self.toggle_text_mode).pack(side='left',fill='x',expand=True,padx=(0,3))
        self.follow_button=self.button(row,'Seguir mouse',self.toggle_follow)
        self.follow_button.pack(side='left',fill='x',expand=True,padx=(3,0))
        dimensions=line(modes)
        tk.Label(dimensions,text='Tamanho (px)',bg=PANEL,fg=MUTED,font=('Segoe UI',9)).pack(side='left',padx=(0,4))
        self.follow_width_input=ttk.Spinbox(dimensions,from_=200,to=1600,increment=20,textvariable=self.follow_width,width=5)
        self.follow_width_input.pack(side='left')
        tk.Label(dimensions,text='×',bg=PANEL,fg=MUTED).pack(side='left',padx=3)
        self.follow_height_input=ttk.Spinbox(dimensions,from_=90,to=900,increment=10,textvariable=self.follow_height,width=5)
        self.follow_height_input.pack(side='left')
        self.button(dimensions,'Aplicar',self.apply_follow_dimensions).pack(side='left',padx=(5,0))
        window=group('Janela',1,1)
        row=line(window)
        check(row,'No topo',self.pin,lambda:root.attributes('-topmost',self.pin.get())).pack(side='left',padx=(0,3))
        check(row,'Excluir captura',self.exclude,self.apply_capture).pack(side='left',padx=3)
        check(row,'Ocultar da barra',self.hide_taskbar,self.apply_taskbar).pack(side='left',padx=(3,0))
        editbar=self.editbar=tk.Frame(root,bg=BG); editbar.pack(fill='x',padx=10,pady=(3,0))
        tk.Label(editbar,text='Arquivo: roteiro.txt',bg=BG,fg=MUTED).pack(side='left')
        self.edit_button=self.button(editbar,'Editar roteiro',self.edit_script);self.edit_button.pack(side='right',padx=2)
        self.reload_button=self.button(editbar,'Recarregar',self.reload);self.reload_button.pack(side='right',padx=2)
        content=self.content=tk.Frame(root,bg=BG); content.pack(fill='both',expand=True,padx=8,pady=4)
        self.shortcuts_panel=tk.Frame(content,bg=PANEL,padx=10,pady=7)
        self.shortcuts_panel.pack(side='right',fill='y',padx=(8,0))
        tk.Label(self.shortcuts_panel,text='Atalhos',fg=FG,bg=PANEL,font=('Segoe UI',11,'bold'),anchor='w').pack(fill='x')
        shortcut_rows=tk.Frame(self.shortcuts_panel,bg=PANEL)
        shortcut_rows.pack(fill='x',pady=(5,2))
        ordered=[Hotkeys.KEYS[7]]+[entry for ident,entry in Hotkeys.KEYS.items() if ident!=7]
        rows=[('Ctrl+Alt+'+letter,Hotkeys.LABELS[action]) for letter,action in ordered]
        rows.extend([('F11','Tela cheia'),('Esc','Sair da tela cheia'),('Ctrl+S','Salvar roteiro*')])
        for i,(keys,label) in enumerate(rows):
            tk.Label(shortcut_rows,text=keys,fg=ACCENT,bg=PANEL,font=('Segoe UI',9,'bold'),anchor='w').grid(row=i,column=0,sticky='w',padx=(0,9))
            tk.Label(shortcut_rows,text=label,fg=FG,bg=PANEL,font=('Segoe UI',9),anchor='w').grid(row=i,column=1,sticky='w')
        tk.Label(self.shortcuts_panel,text='*Durante a edição',fg=MUTED,bg=PANEL,font=('Segoe UI',8),anchor='w').pack(fill='x')
        tk.Checkbutton(self.shortcuts_panel,text='Atalhos globais',variable=self.global_shortcuts,command=self.apply_shortcuts,bg=PANEL,fg=FG,activebackground=PANEL,activeforeground=FG,selectcolor=BG,font=('Segoe UI',9),anchor='w').pack(fill='x',pady=(3,0))
        tk.Label(self.shortcuts_panel,textvariable=self.key_status,bg=PANEL,fg=MUTED,anchor='w',justify='left',wraplength=210,font=('Segoe UI',8)).pack(fill='x')
        self.reader=tk.Frame(content,bg=BG);self.reader.pack(side='left',fill='both',expand=True)
        # Fica disponível mesmo sem a moldura, com uma pista de recuperação.
        self.restore_hint=tk.Button(self.reader,text='Voltar · Ctrl+Alt+R',command=self.restore_controls,
                                    bg=PANEL,fg=FG,activebackground='#405269',activeforeground=FG,
                                    relief='flat',font=('Segoe UI',8),padx=7,pady=2,cursor='hand2')
        self.canvas=tk.Canvas(self.reader,bg=BG,highlightthickness=0,yscrollincrement=1)
        self.scroll=ttk.Scrollbar(self.reader,orient='vertical',command=self.scroll_command); self.scroll.pack(side='right',fill='y')
        self.canvas.pack(side='left',fill='both',expand=True)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.items=[]; self.anchors=[]; self.build_items()
        self.canvas.bind('<Configure>',self.on_resize)
        self.canvas.bind('<MouseWheel>',self.wheel)
        self.canvas.bind('<Button-4>',lambda e:self.move(-65)); self.canvas.bind('<Button-5>',lambda e:self.move(65))
        self.canvas.bind('<ButtonPress-1>',self.drag_start)
        self.canvas.bind('<B1-Motion>',self.drag_move)
        self.canvas.bind('<Double-Button-1>',self.double_click)
        bottom=self.bottom=tk.Frame(root,bg=PANEL); bottom.pack(before=self.content,side='bottom',fill='x',padx=8,pady=(0,7))
        self.status_label=tk.Label(bottom,textvariable=self.status,bg=PANEL,fg=ACCENT,anchor='w',font=('Segoe UI',9))
        self.status_label.pack(fill='x',padx=7,pady=3)
        self.hotkeys=Hotkeys()
        root.protocol('WM_DELETE_WINDOW',self.close)
        # Prioridade antes dos atalhos padrão dos widgets ttk (ex.: copiar/colar).
        for key,_ in Hotkeys.KEYS.values():
            for char in (key.lower(),key.upper()):
                root.bind_class('TeleprompterShortcut',f'<Control-Alt-KeyPress-{char}>',self.local_shortcut)
        self.install_shortcuts(root)
        root.bind('<Map>',self.on_map,add='+')
        root.bind('<Unmap>',self.on_unmap,add='+')
        root.bind('<F11>',self.toggle_fullscreen)
        root.bind('<Escape>',self.escape_key)
        self.select(0)
        root.after(250,self.apply_capture)
        root.after(30,self.tick)
        root.after(20,self.follow_tick)
        root.after(80,self.poll_keys)
        self.apply_shortcuts()
    def install_shortcuts(self,widget):
        tags=widget.bindtags()
        if 'TeleprompterShortcut' not in tags:
            widget.bindtags(('TeleprompterShortcut',)+tags)
        for child in widget.winfo_children():self.install_shortcuts(child)
    def local_shortcut(self,event):
        # keysym é a letra; event.char pode ser um caractere de controle.
        if event.state & 0x1:return
        key=event.keysym.upper()
        for letter,action in self.hotkeys.KEYS.values():
            if key==letter:
                if key not in self.global_active:self.dispatch(action)
                return 'break'
    def apply_shortcuts(self):
        if sys.platform!='win32' or not self.native_available:
            self.global_shortcuts.set(False);self.global_active=set()
            self.key_status.set('Somente atalhos locais.')
            return
        if self.global_shortcuts.get():
            self.key_status.set('Registrando atalhos globais…')
        else:
            self.global_active=set()
            self.key_status.set('Atalhos locais ativos.')
        self.hotkeys.commands.put(self.global_shortcuts.get())
    def toggle_shortcuts(self):
        self.global_shortcuts.set(not self.global_shortcuts.get());self.apply_shortcuts()
    def release_shortcuts(self):
        self.global_shortcuts.set(False);self.apply_shortcuts()
    def sync_window_controls(self):
        if self.hide_taskbar.get() and not self.text_only:
            self.window_controls.pack(side='right',padx=(2,4))
        else:
            self.window_controls.pack_forget()
    def toggle_fullscreen(self,event=None):
        if not self.text_only and not self.hidden:
            self.root.attributes('-fullscreen',not bool(self.root.attributes('-fullscreen')))
            self.schedule_capture()
        return 'break'
    def exit_fullscreen(self,event=None):
        if self.root.attributes('-fullscreen'):
            self.root.attributes('-fullscreen',False)
            self.schedule_capture()
            return 'break'
    def escape_key(self,event=None):
        if self.text_only:
            self.restore_controls()
            return 'break'
        return self.exit_fullscreen(event)
    def minimize(self):
        self.exit_fullscreen()
        self.stop_follow()
        self.running=False;self.play.configure(text='Rolar')
        if self.tray_ready and (self.hide_taskbar.get() or self.text_only):
            self.hidden=True;self.root.withdraw()
        else:
            self.hidden=False;self.root.iconify()
    def on_map(self,event):
        if event.widget is self.root and not self.hidden:self.schedule_capture()
    def on_unmap(self,event):
        if event.widget is self.root and self.root.state()=='iconic':
            self.stop_follow()
            self.running=False;self.play.configure(text='Rolar')
    def dispatch(self,value):
        if self.editor is not None and value not in ('restore','global_shortcuts','slower','faster'):return
        {'slower':lambda:self.change_speed(-5),'faster':lambda:self.change_speed(5),'toggle':self.toggle,'next':lambda:self.change(1),'previous':lambda:self.change(-1),'reset':self.reset,'text_mode':self.toggle_text_mode,'restore':self.restore_controls,'visibility':self.toggle_visibility,'global_shortcuts':self.toggle_shortcuts,'ink_toggle':self.toggle_ink,'follow':self.toggle_follow}[value]()
    def button(self,parent,text,command):
        return tk.Button(parent,text=text,command=command,bg='#303d4e',fg=FG,activebackground='#405269',activeforeground=FG,relief='flat',padx=8,pady=4,cursor='hand2')
    def apply_capture(self):
        if self.capture_job is not None:
            self.root.after_cancel(self.capture_job); self.capture_job=None
        requested=self.exclude.get(); ok,msg=capture_affinity(self.root,requested)
        self.capture_ok=bool(ok and requested)
        self.status.set(msg); self.status_label.configure(fg=ACCENT if self.capture_ok else '#ffd39b')
        return ok
    def schedule_capture(self):
        if self.capture_job is not None:self.root.after_cancel(self.capture_job)
        self.capture_job=self.root.after(150,self.apply_capture)
    def change_opacity(self,value):
        value=max(10,min(100,float(value)))
        self.opacity_label.set(f'{round(value)}%')
        self.root.attributes('-alpha',value/100)
        self.schedule_capture()
    def change_ink(self):
        color={'Claro':FG,'Escuro':'#08090a','Amarelo':'#ffe37a'}.get(self.ink.get(),FG)
        # No modo normal, fundo claro para texto preto. No modo texto, a chave
        # de transparência permanece BG, independentemente da cor das letras.
        self.canvas.configure(bg='#f4f5f7' if not self.text_only and self.ink.get()=='Escuro' else BG)
        for item in self.items:
            self.canvas.itemconfigure(item,fill=color)
    def toggle_ink(self):
        self.ink.set('Claro' if self.ink.get()=='Escuro' else 'Escuro')
        self.change_ink()
    def apply_follow_dimensions(self):
        try:w,h=follow_dimensions(self.follow_width.get(),self.follow_height.get())
        except (ValueError,TypeError):
            self.status.set('Informe largura e altura em números inteiros.');return False
        self.follow_dimensions=(w,h)
        self.follow_width.set(str(w));self.follow_height.set(str(h))
        try:save_follow_dimensions(w,h)
        except OSError as exc:
            self.status.set(f'Tamanho aplicado nesta sessão, mas não salvo: {exc}');return True
        self.status.set(f'Tamanho seguir mouse: {w} × {h} px.');return True
    def toggle_follow(self):
        if self.following:
            self.stop_follow();return
        if self.editor is not None or self.hidden or self.root.state() in ('iconic','withdrawn'):return
        if sys.platform!='win32':
            self.status.set('Seguir mouse disponível no Windows.');return
        if not self.apply_follow_dimensions():return
        if not self.text_only:self.toggle_text_mode()
        if not self.text_only:return
        self.root.update_idletasks()
        self.follow_geometry=self.root.geometry()
        self.follow_side=None;self.follow_last=None;self.follow_monitor=None
        self.following=True;self.follow_button.configure(text='Parar de seguir')
        w,h=self.follow_dimensions
        self.root.geometry(f'{w}x{h}')
        self.root.update_idletasks();self.reflow(preserve=True)
        self.schedule_capture()
    def stop_follow(self):
        if not self.following:return
        self.following=False;self.follow_button.configure(text='Seguir mouse');self.follow_side=None;self.follow_last=None;self.follow_monitor=None
        if self.follow_geometry:
            self.root.geometry(self.follow_geometry);self.follow_geometry=None
            self.root.update_idletasks();self.reflow(preserve=True)
    def follow_tick(self):
        if not self.alive:return
        if self.following and not self.hidden and self.root.state()=='normal':
            try:
                pointer_follow(self)
            except Exception as exc:
                self.stop_follow();self.status.set(f'Seguir mouse interrompido: {exc}')
        self.root.after(20,self.follow_tick)
    def toggle_taskbar(self):
        self.hide_taskbar.set(not self.hide_taskbar.get()); self.apply_taskbar()
    def apply_taskbar(self):
        if sys.platform!='win32':
            self.hide_taskbar.set(False);return
        if self.hide_taskbar.get() and not self.tray_ready:
            self.hide_taskbar.set(False);self.status.set('Área de notificação indisponível; mantendo botão na barra de tarefas.');return
        if self.text_only:
            # Modo sem moldura já não tem botão normal na barra.
            # A preferência é aplicada ao voltar ao modo normal.
            return
        self.exit_fullscreen()
        try:self.remap_window()
        except (tk.TclError,OSError) as exc:
            self.hide_taskbar.set(False)
            self.root.attributes('-toolwindow',False)
            self.root.deiconify();self.status.set(f"Não foi possível alterar a barra: {exc}")
        self.sync_window_controls()
    def restore_controls(self):
        self.exit_fullscreen()
        self.stop_follow()
        # Recuperação independente do estado da janela, inclusive a 10% de opacidade.
        self.hidden=False;self.running=False;self.hide_taskbar.set(False);self.play.configure(text='Rolar')
        self.opacity.set(100);self.opacity_label.set('100%')
        self.set_text_layout(False)
        try:
            self.remap_window()
        except (tk.TclError,OSError) as exc:
            self.root.overrideredirect(False);self.root.attributes('-alpha',1.0)
            self.root.deiconify();self.status.set(f'Restauração parcial: {exc}')
        self.root.lift();self.reflow(preserve=True)
    def toggle_visibility(self):
        # Não altera a opacidade, parte ou modo de leitura ao recuperar.
        if self.hidden or self.root.state() in ('iconic','withdrawn'):
            self.hidden=False
            self.root.deiconify()
            self.root.lift()
            self.schedule_capture()
            return
        self.minimize()
    def remap_window(self):
        """Aplica estilo do Tk e revalida afinidade no HWND remapeado."""
        r=self.root
        r.update_idletasks()
        x,y=r.winfo_x(),r.winfo_y(); w,h=r.winfo_width(),r.winfo_height()
        r.withdraw()
        r.overrideredirect(self.text_only)
        if sys.platform=='win32':
            r.attributes('-toolwindow', bool(self.text_only or self.hide_taskbar.get()))
            r.attributes('-transparentcolor', BG if self.text_only else '')
        r.attributes('-alpha',self.opacity.get()/100)
        r.attributes('-topmost',self.pin.get())
        r.geometry(f'{w}x{h}{x:+d}{y:+d}')
        r.update_idletasks()
        # Tenta definir antes de remapear; confirma novamente depois.
        if sys.platform=='win32': capture_affinity(r,self.exclude.get())
        r.deiconify();r.update_idletasks()
        ok=self.apply_capture()
        if self.exclude.get() and not ok:
            return False
        return True
    def set_text_layout(self,enabled):
        self.text_only=enabled
        if enabled:
            for widget in (self.top,self.settings,self.editbar,self.bottom,self.scroll,self.shortcuts_panel):widget.pack_forget()
            self.restore_hint.pack(before=self.canvas,side='bottom',anchor='e',padx=4,pady=3)
            self.content.pack_configure(padx=0,pady=0)
            self.root.minsize(200,90)
        else:
            self.top.pack(before=self.content,fill='x',padx=8,pady=(8,3))
            self.restore_hint.pack_forget()
            self.settings.pack(before=self.content,fill='x',padx=8,pady=(3,3))
            self.editbar.pack(before=self.content,fill='x',padx=10,pady=(3,0))
            self.bottom.pack(before=self.content,side='bottom',fill='x',padx=8,pady=(0,7))
            self.shortcuts_panel.pack(before=self.reader,side='right',fill='y',padx=(8,0))
            if self.editor is None:self.scroll.pack(before=self.canvas,side='right',fill='y')
            self.content.pack_configure(padx=8,pady=4)
            self.root.minsize(860,550)
        self.sync_window_controls()
        self.change_ink()
    def toggle_text_mode(self):
        if self.editor is not None:return
        # Minimizar é uma ação independente; restaure pelo ícone do Windows.
        if self.hidden or self.root.state() in ('iconic','withdrawn'):
            return
        if sys.platform!='win32':
            self.status.set('Modo somente texto transparente disponível no Windows.');return
        if not self.text_only and not self.tray_ready:
            self.status.set('Ícone de recuperação indisponível; modo somente texto não ativado.');return
        self.exit_fullscreen()
        if self.text_only:self.stop_follow()
        self.set_text_layout(not self.text_only)
        try:
            ok=self.remap_window()
        except (tk.TclError,OSError) as exc:
            ok=False;self.status.set(str(exc))
        if not ok and self.exclude.get() and self.text_only:
            # Não deixa a interface sem controles se a exclusão não foi confirmada.
            self.set_text_layout(False)
            try:self.remap_window()
            except (tk.TclError,OSError):self.root.deiconify()
            self.status.set('Modo só texto cancelado: exclusão de captura não confirmada. Teste com o OBS parado.')
        elif not ok:self.root.deiconify()
        self.reflow(preserve=True)
    def drag_start(self,e):
        self.canvas.focus_set()
        if self.text_only and not self.following:self.drag_origin=(e.x_root,e.y_root,self.root.winfo_x(),self.root.winfo_y())
    def drag_move(self,e):
        if self.text_only and not self.following and self.drag_origin:
            sx,sy,x,y=self.drag_origin
            self.root.geometry(f'{x+e.x_root-sx:+d}{y+e.y_root-sy:+d}')
    def double_click(self,e):
        if self.text_only:self.toggle_text_mode()
    def build_items(self):
        for item in self.items:self.canvas.delete(item)
        self.items=[];self.anchors=[]
        for i,p in enumerate(self.parts):
            self.items.append(self.canvas.create_text(18,10,anchor='nw',fill=FG,font=self.fnt,justify='left',text=f'PARTE {i+1:02d} — {p["titulo"]}\n\n{p["texto"]}'))
        self.change_ink()
    def apply_parts(self,parts):
        target=min(self.index,len(parts)-1)
        self.parts=parts;self.choices=[f'{i+1:02d} · {p["titulo"]}' for i,p in enumerate(parts)]
        self.combo['values']=self.choices;self.build_items();self.select(target)
    def reload(self):
        if self.editor is not None:return
        try:parts=load_script()
        except Exception as exc:
            messagebox.showerror('Roteiro',str(exc),parent=self.root);return
        self.apply_parts(parts)
    def update_speed_label(self,*_):
        self.speed_label.set(f'{round(self.speed.get())} px/s')
    def change_speed(self,delta):
        self.speed.set(max(5,min(100,round(self.speed.get())+delta)))
    def edit_script(self):
        if self.editor is not None:return
        if self.text_only:return
        self.running=False;self.play.configure(text='Rolar')
        try:original=SCRIPT_PATH.read_text(encoding='utf-8-sig')
        except OSError as exc:
            messagebox.showerror('Roteiro',str(exc),parent=self.root);return
        self.editor_original=original
        self.canvas.pack_forget();self.scroll.pack_forget()
        frame=self.editor=tk.Frame(self.reader,bg=BG);frame.pack(fill='both',expand=True)
        tk.Label(frame,text='EDITANDO — # Título separa as partes.',bg=BG,fg=ACCENT,anchor='w').pack(fill='x',padx=4,pady=(2,4))
        controls=tk.Frame(frame,bg=BG);controls.pack(side='bottom',fill='x',pady=4)
        self.button(controls,'Salvar e aplicar',self.save_editor).pack(side='right',padx=4)
        self.button(controls,'Cancelar',self.cancel_editor).pack(side='right',padx=4)
        body=tk.Frame(frame,bg=BG);body.pack(fill='both',expand=True)
        text=self.editor_text=tk.Text(body,wrap='word',undo=True,bg=PANEL,fg=FG,insertbackground=FG,font=('Segoe UI',13),padx=10,pady=10)
        scroll=ttk.Scrollbar(body,command=text.yview);scroll.pack(side='right',fill='y')
        text.configure(yscrollcommand=scroll.set);text.pack(side='left',fill='both',expand=True)
        text.insert('1.0',original);text.edit_reset()
        text.bind('<Control-s>',lambda e:(self.save_editor(),'break')[1])
        self.install_shortcuts(frame)
        self.edit_button.configure(state='disabled');self.reload_button.configure(state='disabled');self.combo.configure(state='disabled')
        text.focus_set()
    def editor_dirty(self):
        return self.editor is not None and self.editor_text.get('1.0','end-1c')!=self.editor_original
    def finish_editor(self):
        self.editor.destroy();self.editor=None;self.editor_text=None
        self.scroll.pack(side='right',fill='y')
        self.canvas.pack(side='left',fill='both',expand=True)
        self.edit_button.configure(state='normal');self.reload_button.configure(state='normal');self.combo.configure(state='readonly')
        self.root.update_idletasks();self.reflow(preserve=True)
        self.canvas.focus_set()
    def cancel_editor(self):
        if self.editor_dirty() and not messagebox.askyesno('Descartar alterações?','Fechar edição sem salvar?',parent=self.root):return
        self.finish_editor()
    def save_editor(self):
        if self.editor is None:return
        try:
            if SCRIPT_PATH.read_text(encoding='utf-8-sig')!=self.editor_original:
                if not messagebox.askyesno('Arquivo alterado','O roteiro.txt mudou fora do aplicativo. Sobrescrever com esta edição?',parent=self.root):return
            parts=save_script(self.editor_text.get('1.0','end-1c'))
        except Exception as exc:
            messagebox.showerror('Não foi possível salvar',str(exc),parent=self.root);return
        self.finish_editor();self.apply_parts(parts)
    def select(self,i):
        if self.editor is not None:return
        target=max(0,min(i,len(self.parts)-1))
        self.running=False;self.play.configure(text='Rolar');self.reflow()
        self.offset=self.anchors[target];self.position()
    def change(self,delta):self.select(self.index+delta)
    def change_font(self,delta):
        self.size.set(max(12,min(46,self.size.get()+delta)))
        self.fnt.configure(size=self.size.get());self.reflow(preserve=True)
    def on_resize(self,event):self.reflow(preserve=True)
    def reflow(self,preserve=False):
        if self.editor is not None:return
        # Mantém a parte e a posição aproximada dentro dela ao redimensionar.
        old=self.anchors[:]
        part=max(0,bisect_right(old,self.offset+0.5)-1) if old else 0
        part=min(part,len(self.items)-1)
        fraction=0.
        if preserve and old and part<len(old):
            end=old[part+1] if part+1<len(old) else self.content_h
            fraction=max(0.,min(1.,(self.offset-old[part])/max(1,end-old[part])))
        w=max(40,self.canvas.winfo_width());h=max(1,self.canvas.winfo_height())
        y=10;self.anchors=[]
        for item in self.items:
            self.anchors.append(y-10)
            self.canvas.coords(item,18,y)
            self.canvas.itemconfigure(item,width=max(20,w-36))
            bbox=self.canvas.bbox(item)
            y=(bbox[3] if bbox else y)+max(28,self.size.get()*2)
        self.content_h=max(h,y,self.anchors[-1]+h)
        self.canvas.configure(scrollregion=(0,0,w,self.content_h))
        if preserve:
            end=self.anchors[part+1] if part+1<len(self.anchors) else self.content_h
            self.offset=self.anchors[part]+fraction*(end-self.anchors[part])
        else:self.offset=0.
        self.position()
    def position(self):
        self.offset=min(max(0.,self.offset),max(0,self.content_h-self.canvas.winfo_height()))
        self.canvas.yview_moveto(self.offset/max(1,self.content_h))
        if self.anchors:
            self.index=max(0,min(len(self.parts)-1,bisect_right(self.anchors,self.offset+0.5)-1))
            if self.combo.current()!=self.index:self.combo.current(self.index)
    def scroll_command(self,*args):
        self.canvas.yview(*args);self.offset=self.canvas.yview()[0]*self.content_h;self.position()
    def wheel(self,e):self.move(-e.delta/120*65)
    def move(self,delta):self.offset+=delta;self.position()
    def reset(self):self.select(0)
    def toggle(self):
        if self.editor is not None:return
        if self.hidden or self.root.state() in ('iconic','withdrawn'):return
        if self.running:self.running=False
        elif self.content_h>self.canvas.winfo_height():
            if self.offset>=self.content_h-self.canvas.winfo_height()-1:self.offset=0;self.position()
            self.running=True
            self.last=time.monotonic()
        self.play.configure(text='Pausar' if self.running else 'Rolar')
    def tick(self):
        if not self.alive:return
        now=time.monotonic();dt=min(.12,now-self.last);self.last=now
        if self.running:
            self.move(self.speed.get()*dt)
            if self.offset>=self.content_h-self.canvas.winfo_height()-1:
                self.running=False;self.play.configure(text='Rolar')
        self.root.after(30,self.tick)
    def poll_keys(self):
        if not self.alive:return
        try:
            while True:
                kind,value=self.hotkeys.events.get_nowait()
                if kind=='global_status':
                    requested,active,failed=value
                    if requested != self.global_shortcuts.get():continue
                    self.global_active=set(active)
                    if requested and failed:
                        detail=', '.join(f'{k} ({err})' for k,err in failed)
                        self.key_status.set(f'Globais: {len(active)}/{len(Hotkeys.KEYS)}. Falha: {detail}. Use o atalho local.')
                    elif active:
                        self.key_status.set(f'Globais: {len(active)}/{len(Hotkeys.KEYS)} ativos.')
                    else:
                        self.key_status.set('Atalhos locais ativos.')
                elif kind=='native_error':
                    self.native_available=False;self.global_active=set();self.global_shortcuts.set(False)
                    self.key_status.set('Falha Win32. Atalhos locais ativos.')
                elif kind=='tray':
                    self.tray_ready=bool(value)
                    # A bandeja não deve mudar o estilo da janela por conta própria.
                    if not self.tray_ready and (self.hide_taskbar.get() or self.text_only or self.hidden):
                        self.hide_taskbar.set(False);self.restore_controls()
                    self.sync_window_controls()
                elif kind=='action':
                    if value=='close':
                        self.close()
                        if not self.alive:return
                    else:self.dispatch(value)
        except queue.Empty:pass
        self.root.after(80,self.poll_keys)
    def close(self):
        if self.editor_dirty() and not messagebox.askyesno('Descartar alterações?','Encerrar sem salvar o roteiro?',parent=self.root):return
        self.alive=False
        if self.capture_job is not None:self.root.after_cancel(self.capture_job)
        self.hotkeys.close();self.root.destroy()

if __name__=='__main__':
    root=tk.Tk()
    try: parts=load_script()
    except Exception as exc:
        root.withdraw();messagebox.showerror('Teleprompter',f'Não foi possível carregar roteiro.txt:\n{exc}');root.destroy();sys.exit(1)
    App(root,parts);root.mainloop()

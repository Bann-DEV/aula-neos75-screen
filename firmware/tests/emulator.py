"""Run the actual linked Thumb machine code; peripheral calls are explicit stubs."""
import ctypes as c
import json
from pathlib import Path
import struct
import zlib
from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3
from unicorn.arm_const import UC_ARM_REG_SP, UC_ARM_REG_LR, UC_ARM_REG_PC

BUILD=Path(__file__).resolve().parents[1]/'build'
FB0_BASE=0x80001058
FB1_BASE=0x800fe604
RGB_BASE=FB1_BASE
REGION_RGB=0x800a9e00
REGION_BYTES=172800
CACHE_BASE=FB1_BASE+480*360*2
CACHE_BYTES=0x7e900-480*360*2
REG_LCD_CR=0x40002014
REG_LCD_L0_ADDR=0x4000204c
REG_JPEG_CR=0x4000b004
REG_DMA2D_CR=0x4000c008

class Image(c.LittleEndianStructure):
    _fields_=[('header',c.c_uint32),('size',c.c_uint32),('data',c.c_uint32)]

class RuntimeLegacy(c.LittleEndianStructure):
    _fields_=[(n,c.c_uint32) for n in ('magic','head','tail','overflow','route')]
    _fields_ += [('reports',(c.c_uint8*64)*32),('tx_head',c.c_uint32),('tx_tail',c.c_uint32),
                ('tx',(c.c_uint8*64)*32)]
    _fields_ += [(n,c.c_uint32) for n in ('active','state','type','total','received','crc','block',
        'ok','errors','seq','last_error','decode_ms','width','height','jpeg_len','screen','image',
        'previous','rgb','copy_offset','boot_tick','confirmed','boot_seen','gui_ticks','frame_tick','restoring')]
    _fields_ += [('descriptor',Image)]
    _fields_ += [(n,c.c_uint32) for n in ('armed','host_tick','previous_page','discard','pages','page',
                                          'canvas','region','rx','ry','rw','rh')]
    _fields_ += [('cache_len',c.c_uint32*8),('cache_crc',c.c_uint32*8),('cache_page',c.c_uint32)]
    _fields_ += [('frame_tag',c.c_uint32),('takeover',c.c_uint32),('pass_',c.c_uint32)]

class Runtime(c.LittleEndianStructure):
    _fields_=[(n,c.c_uint32) for n in ('magic','head','tail','overflow','route')]
    _fields_ += [('reports',(c.c_uint8*64)*64),('tx_head',c.c_uint32),('tx_tail',c.c_uint32),
                ('tx',(c.c_uint8*64)*32)]
    _fields_ += [(n,c.c_uint32) for n in ('active','state','type','total','received','crc','block',
        'ok','errors','seq','last_error','decode_ms','width','height','jpeg_len','screen','image',
        'previous','rgb','copy_offset','boot_tick','confirmed','boot_seen','gui_ticks','frame_tick','restoring')]
    _fields_ += [('descriptor',Image)]
    _fields_ += [(n,c.c_uint32) for n in ('armed','host_tick','previous_page','discard','pages','page',
                                          'canvas','region','rx','ry','rw','rh')]
    _fields_ += [('cache_len',c.c_uint32*8),('cache_crc',c.c_uint32*8),('cache_page',c.c_uint32)]
    _fields_ += [('frame_tag',c.c_uint32),('takeover',c.c_uint32),('pass_',c.c_uint32)]
    _fields_ += [(n,c.c_uint32) for n in ('front','back','rx_off','bl_override','bl_percent',
                                          'overflow_count','dma2d_ops','flips','ring_peak','tx_peak')]

class Machine:
    def __init__(self,variant='dev',cpu_model=None,build_dir=None):
        build_dir=Path(build_dir) if build_dir else BUILD
        meta=json.loads((build_dir/f'neos75_rt_{variant}.json').read_text())
        self.meta=meta
        self.patch_version=int(meta.get('patch_version',1))
        self.symbols={k:int(v,16) for k,v in meta['symbols'].items()}
        a={k:int(v,16) for k,v in meta.get('addrs',{}).items()}
        self.addrs=a
        self.uc=Uc(UC_ARCH_ARM,UC_MODE_THUMB|UC_MODE_MCLASS)
        if cpu_model is not None: self.uc.ctl_set_cpu_model(cpu_model)
        self.uc.mem_map(0,0x80000)
        self.uc.mem_map(0x20000000,0x10000)
        self.uc.mem_map(0x40002000,0x1000)
        self.uc.mem_map(0x4000b000,0x1000)
        self.uc.mem_map(0x4000c000,0x1000)
        self.uc.mem_map(0x80000000,0x200000)
        self.uc.mem_write(0x8000,(build_dir/f'neos75_rt_{variant}.bin').read_bytes())
        self.uc.mem_write(REG_LCD_L0_ADDR,struct.pack('<I',FB0_BASE))
        self.uc.mem_write(a.get('ADDR_BRIGHTNESS',0x20004790),b'\x05')
        self.sent=[]; self.calls=[]; self.call_args=[]; self.decode_success=True
        self.decode_return_zero=False; self.decode_done_byte=None
        self.wedge_on_fail=False; self.jpeg_wedged=False
        self.jpeg_resets=0; self.jpeg_cr_writes=[]
        self.lcd_flips=[]; self.dma2d_ops=[]; self.backlight_calls=[]; self.flush_ready_calls=[]
        self._dma_pending=False; self._lcd_pending=False
        self.decode_pattern='fixed'   # 'input': pixels derived from the JPEG bytes (which image was decoded)
        self.pending_knobs=[]; self.pending_codes=[]; self.current_screen=0x80003000
        self.objects={}; self.decode_calls=[]; self.invalidated=[]
        self.alloc=0x80060000
        self.stubs={0x2637c:self.allocate,
                    a.get('FN_LV_OBJ_CREATE',0x26dd4):lambda:0x80001000,
                    a.get('FN_LV_IMG_CREATE',0x2412c):lambda:0x80002000,
                    a.get('FN_LV_SCR_ACT',0x2b114):lambda:self.current_screen,
                    a.get('FN_LV_OBJ_SET_SIZE',0x2a770):lambda:self.object_set('size',2),
                    a.get('FN_LV_OBJ_SET_POS',0x2a6e8):lambda:self.object_set('pos',2),
                    a.get('FN_LV_SCR_LOAD',0x2b120):self.load_screen,
                    a.get('FN_LV_CLEAR_INSETS',0x2aa60):self.clear_insets,
                    a.get('FN_LV_SET_SCROLLBAR',0x2a744):lambda:self.object_set('scrollbar',1),
                    a.get('FN_LV_SET_BG_COLOR',0x2a9b4):lambda:self.object_set('bg_color',1),
                    a.get('FN_LV_SET_BG_GRAD',0x2a9c4):lambda:self.object_set('bg_gradient',1),
                    a.get('FN_LV_SET_BG_OPA',0x2a9d4):lambda:self.object_set('bg_opa',1),
                    a.get('FN_LV_OBJ_ADD_FLAG',0x26798):lambda:self.visibility(True),
                    a.get('FN_LV_OBJ_CLEAR_FLAG',0x26cb8):lambda:self.visibility(False),
                    a.get('FN_LV_CACHE_INVAL',0x23fa0):lambda:0,
                    a.get('FN_CLOSE_COOKIE',0x235d4):self.clear_resource_cookie,
                    a.get('FN_LV_IMG_SET_SRC',0x24e78):lambda:self.object_set('source',1),
                    a.get('FN_LV_OBJ_INVAL',0x29558):lambda:0,
                    a.get('FN_LV_OBJ_INVAL_AREA',0x295a4):self.invalidate_area,
                    a.get('FN_LV_DISP_FLUSH_READY',0x20824):self.flush_ready,
                    a.get('FN_BACKLIGHT_SET',0x1dadc):self.backlight_set,
                    a.get('FN_USB_SEND',0x32034):self.send,
                    a.get('FN_JPEG_DECODE',0x1cb88):self.decode,
                    a.get('FN_TRIAL_CONFIRM',0x2e010):lambda:1,
                    a.get('FN_HEAP_INIT',0x2c88c):lambda:self.uc.reg_read(UC_ARM_REG_R0),
                    a.get('FN_STATIC_SAVE',0x17a1c):lambda:0,
                    a.get('FN_STOCK_KEY',0x1d094):self.stock_key,
                    a.get('FN_POLL_ACTIVE',0x33fa4):lambda:0,
                    a.get('FN_KEY_PUSH',0x1cd4c):self.key_push,
                    a.get('FN_STOP_ANIM1',0x33f64):lambda:0,
                    a.get('FN_STOP_ANIM2',0x33f80):lambda:0,
                    a.get('FN_STOP_ANIM3',0x33f88):lambda:0}
        self.stubs.update({addr:lambda:0 for n,addr in self.symbols.items() if n.startswith('stock_')})
        self.code_start=int(meta.get('appended_start','0x4ab00'),16)
        self.allowed_exec=set()
        self.uc.hook_add(UC_HOOK_CODE,self.hook)
        self.uc.hook_add(UC_HOOK_MEM_WRITE,self.jpeg_cr_write,begin=REG_JPEG_CR,end=REG_JPEG_CR+3)
        self.uc.hook_add(UC_HOOK_MEM_WRITE,self.lcd_cr_write,begin=REG_LCD_CR,end=REG_LCD_CR+3)
        self.uc.hook_add(UC_HOOK_MEM_WRITE,self.dma2d_cr_write,begin=REG_DMA2D_CR,end=REG_DMA2D_CR+3)
        self.call('rt_init')
        self.uc.mem_write(a.get('ADDR_PAGE_GATE',0x2000bf77),b'\x01')

    def hook(self,uc,address,size,_):
        if self._lcd_pending:
            self._lcd_pending=False
            cr=struct.unpack('<I',uc.mem_read(REG_LCD_CR,4))[0]
            if cr&0x8000:
                l0=struct.unpack('<I',uc.mem_read(REG_LCD_L0_ADDR,4))[0]
                self.lcd_flips.append(l0)
                uc.mem_write(REG_LCD_CR,struct.pack('<I',cr&~0x8000))
        if self._dma_pending:
            self._dma_pending=False
            read=lambda off:struct.unpack('<I',uc.mem_read(REG_DMA2D_CR+off,4))[0]
            value=read(0)
            if value&1:
                nlr=read(0x38)
                w=(nlr>>16)+1; h=(nlr&0xffff)+1
                dst=read(0x28); o_off=read(0x2c)
                dst_stride=w+o_off
                mode=value&0x300
                if mode==0x300:
                    color=read(0x34)&0xffff
                    row=struct.pack('<H',color)*w
                    if o_off==0:
                        uc.mem_write(dst,row*h)
                    else:
                        for r in range(h):
                            uc.mem_write(dst+r*dst_stride*2,row)
                    self.dma2d_ops.append(('fill',dst,color,w,h,dst_stride))
                else:
                    src=read(0x08); fg_off=read(0x0c)
                    src_stride=w+fg_off
                    if o_off==0 and fg_off==0:
                        uc.mem_write(dst,bytes(uc.mem_read(src,w*h*2)))
                    else:
                        for r in range(h):
                            row=bytes(uc.mem_read(src+r*src_stride*2,w*2))
                            uc.mem_write(dst+r*dst_stride*2,row)
                    self.dma2d_ops.append(('copy',dst,src,w,h,dst_stride,src_stride))
                uc.mem_write(REG_DMA2D_CR,struct.pack('<I',value&~1))
        if address==0x7e000: uc.emu_stop(); return
        if address in self.stubs:
            self.calls.append(address)
            self.call_args.append((address,*(uc.reg_read(r) for r in
                (UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3))))
            value=self.stubs[address]()
            uc.reg_write(UC_ARM_REG_R0,value)
            uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
        elif address<self.code_start and address not in self.allowed_exec:
            raise AssertionError(f'Unexpected stock/peripheral execution at {address:#x}')

    def allocate(self):
        result=self.alloc; self.alloc+=self.uc.reg_read(UC_ARM_REG_R0)+16; return result
    def load_screen(self):
        self.current_screen=self.uc.reg_read(UC_ARM_REG_R0); return 0
    def flush_ready(self):
        self.flush_ready_calls.append(self.uc.reg_read(UC_ARM_REG_R0)); return 0
    def backlight_set(self):
        self.backlight_calls.append(self.uc.reg_read(UC_ARM_REG_R0)); return 0
    def stock_key(self):
        code=self.uc.reg_read(UC_ARM_REG_R0)
        cur_page=self.addrs.get('ADDR_CUR_PAGE',0x200044ad)
        if code in (0x11,0x14,0x12,0x13):
            page=self.uc.mem_read(cur_page,1)[0]
            page=(page+(1 if code in (0x12,0x13) else -1))%6
            self.uc.mem_write(cur_page,bytes([page]))
            self.current_screen=0x80003000+page*0x100
        return 0
    def object_set(self,key,count):
        obj=self.uc.reg_read(UC_ARM_REG_R0)
        self.objects.setdefault(obj,{})[key]=tuple(self.uc.reg_read(r) for r in
            (UC_ARM_REG_R1,UC_ARM_REG_R2)[:count])
        return 0
    def visibility(self,hidden):
        obj=self.uc.reg_read(UC_ARM_REG_R0)
        if self.uc.reg_read(UC_ARM_REG_R1)&1:
            self.objects.setdefault(obj,{})['hidden']=hidden
        return 0
    def clear_insets(self):
        self.objects.setdefault(self.uc.reg_read(UC_ARM_REG_R0),{})['padding']=(0,0,0,0)
        return 0
    def clear_resource_cookie(self):
        self.uc.mem_write(0x20003b78,bytes(4)); return 0
    def send(self):
        self.sent.append(bytes(self.uc.mem_read(self.uc.reg_read(UC_ARM_REG_R0),64))); return 0
    def jpeg_cr_write(self,uc,access,address,size,value,_):
        if address==REG_JPEG_CR:
            self.jpeg_cr_writes.append((size,value))
            if value&8:
                self.jpeg_resets+=1
                self.jpeg_wedged=False
    def lcd_cr_write(self,uc,access,address,size,value,_):
        if address==REG_LCD_CR and (value&0x8000):
            self._lcd_pending=True
    def dma2d_cr_write(self,uc,access,address,size,value,_):
        if address==REG_DMA2D_CR and (value&1) and not getattr(self,'native',False):
            self._dma_pending=True
    def decode(self):
        # Model hardware self-clearing bit 3 of JPEG->CR before starting a new decode.
        cr=struct.unpack('<I',self.uc.mem_read(REG_JPEG_CR,4))[0]
        if cr&8:
            self.uc.mem_write(REG_JPEG_CR,struct.pack('<I',cr&~8))
        args=tuple(self.uc.reg_read(r) for r in
                   (UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3))
        args+=struct.unpack('<II',self.uc.mem_read(self.uc.reg_read(UC_ARM_REG_SP),8))
        self.decode_calls.append(args)
        if self.jpeg_wedged:
            self.uc.mem_write(self.addrs.get('ADDR_JPEG_DONE',0x20003662),b'\x00')
            return 0
        ret_ok=self.decode_success and not self.decode_return_zero
        done_byte=(1 if self.decode_success else 0) if self.decode_done_byte is None else (self.decode_done_byte&0xff)
        ok=ret_ok and bool(done_byte)
        # Deterministic peripheral output, not a simulation of JPEG hardware.
        if ok:
            state=self.state()
            # V3/V4 keep the tile buffer directly after the full LVGL canvas.
            # V5 moved it to a separate area to make room for the page cache.
            region_rgb=(self.addrs['ADDR_RGB_BASE']+480*360*2 if self.patch_version<5 else REGION_RGB)
            if args[3]==region_rgb:
                # region or small full frame decoded into REGION_RGB
                if state.region in (1,3):
                    size=state.rw*state.rh*2
                    assert size<=args[4]
                    if self.decode_pattern=='input':
                        word=struct.pack('<H',zlib.crc32(bytes(self.uc.mem_read(args[0],args[1])))&0xffff)
                        self.uc.mem_write(args[3],word*(size//2))
                    else:
                        self.uc.mem_write(args[3],b''.join(struct.pack('<I',0xa0000000+i) for i in range(size//4)))
                else:
                    size=(state.width*state.height or 480*360)*2
                    assert size<=args[4]
                    if self.decode_pattern=='input':
                        word=struct.pack('<H',zlib.crc32(bytes(self.uc.mem_read(args[0],args[1])))&0xffff)
                        self.uc.mem_write(args[3],word*(size//2))
                    else:
                        self.uc.mem_write(args[3],bytes.fromhex('34 12')*(size//2))
            else:
                if state.active and self.patch_version<5:
                    assert self.objects[state.image]['hidden']
                size=(state.width*state.height or 480*360)*2
                assert size<=args[4]
                if self.decode_pattern=='input':
                    word=struct.pack('<H',zlib.crc32(bytes(self.uc.mem_read(args[0],args[1])))&0xffff)
                    self.uc.mem_write(args[3],word*(size//2))
                else:
                    self.uc.mem_write(args[3],bytes.fromhex('34 12')*(size//2))
        elif self.wedge_on_fail:
            self.jpeg_wedged=True
        self.uc.mem_write(self.addrs.get('ADDR_JPEG_DONE',0x20003662),bytes([done_byte]))
        return self.uc.reg_read(UC_ARM_REG_R3) if ret_ok else 0

    def invalidate_area(self):
        obj=self.uc.reg_read(UC_ARM_REG_R0)
        self.invalidated.append((obj,struct.unpack('<4h',self.uc.mem_read(self.uc.reg_read(UC_ARM_REG_R1),8))))
        return 0

    def call(self,name,*args,limit=3000000):
        for reg,value in zip((UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3),args):
            self.uc.reg_write(reg,value)
        self.uc.reg_write(UC_ARM_REG_SP,0x2000f000)
        self.uc.reg_write(UC_ARM_REG_LR,0x7e001)
        self.uc.emu_start(self.symbols[name]|1,0,count=limit)
        assert self.uc.reg_read(UC_ARM_REG_PC)==0x7e000, f'{name} exceeded instruction limit'
        assert self.uc.reg_read(UC_ARM_REG_SP)==0x2000f000, f'{name} unbalanced stack'
        return self.uc.reg_read(UC_ARM_REG_R0)

    def _rt_cls(self):
        return Runtime if self.patch_version>=5 else RuntimeLegacy

    def state(self):
        cls=self._rt_cls()
        return cls.from_buffer_copy(self.uc.mem_read(self.symbols['rt'],c.sizeof(cls)))
    def set(self,name,value):
        cls=self._rt_cls()
        self.uc.mem_write(self.symbols['rt']+getattr(cls,name).offset,struct.pack('<I',value))
    def packet(self,name,p):
        self.uc.mem_write(0x2000e000,bytes(p).ljust(64,b'\0'))
        return self.call(name,0x2000e000)
    def hid(self,p):
        self.uc.mem_write(0x2000e000,bytes(p).ljust(64,b'\0'))
        if p[0]==0xba: self.call('rt_ba',0x2000e000,64,0xc)
        else: self.call('rt_usb',0,0x2000e000,64)
    def inject_knob(self,direction):
        assert direction in (-1,1)
        self.pending_knobs.append(direction)
    def key_push(self):
        kind,value=self.uc.reg_read(UC_ARM_REG_R0),self.uc.reg_read(UC_ARM_REG_R1)
        code={
            (0,0):0x0a,(0,6):0x1b,
            (1,0):0x11,(1,6):0x0b,
            (2,0):0x12,(2,6):0x09,
            (3,0):0x0a,(3,6):0x02,
            (4,0):0x08,(4,6):0x03,
            (5,0):0x04,(5,6):0x03,
            (6,0):0x05,(6,6):0x03,
            (7,0):0x06,(7,6):0x03,
            (9,0):0x53,
        }.get((kind,value))
        assert code is not None, f'unexpected key message {(kind,value)}'
        self.pending_codes.append(code)
        return 0
    def gui(self):
        while self.pending_knobs:
            direction=self.pending_knobs.pop(0)
            self.call('rt_key',0x13 if direction==1 else 0x14)
        while self.pending_codes:
            self.call('rt_key',self.pending_codes.pop(0))
        self.call('rt_gui',0)
    def advance(self,milliseconds):
        assert milliseconds>=0
        t_addr=self.addrs.get('ADDR_TICKS',0x20003a54)
        tick=(struct.unpack('<I',self.uc.mem_read(t_addr,4))[0]+milliseconds)&0xffffffff
        for address in (t_addr,t_addr+4,0x2000bfcc if t_addr==0x20003a54 else 0x2000bfa4):
            self.uc.mem_write(address,struct.pack('<I',tick))
        self.gui()
    def control(self,sub):
        p=bytearray([0xa5,0x3b,0,2,0,sub]); p.append(sum(p[1:])%256^255)
        self.hid(p); self.gui()
        for _ in range(32):
            if self.state().tx_head==self.state().tx_tail: break
            self.gui()

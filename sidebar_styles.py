"""Compact horizontal toolbar. The live window and gallery use the same RGBA tiles."""
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw
from ui_render import font, raster_cache

STYLES = {'01':'横向细框','02':'纯数字','03':'无标签胶囊','04':'浅底数字','05':'框外标签',
          '06':'底部分隔','07':'缩写标签','08':'单位弱化','09':'侧线识别','10':'标签底线'}
BAR_HEIGHT = 30
MODULE_WIDTH = 44
VALUE_SIZE = 12.5
LABEL_SIZE = 10.75
PAIR_GAP = 8.5
FRAME_INSET = 5.5
FRAME_TOP = 3.5
FRAME_RADIUS = 7


@dataclass(frozen=True)
class Palette:
    value: str
    label: str
    line: str
    track: str
    fill: tuple
    hover: tuple
    running: str
    unread: str
    amber: str
    error: str


LIGHT = Palette('#383835','#686762','#dad9d6','#d3d2ce',(68,65,59,15),(61,59,54,16),
                '#428768','#5884b3','#b38338','#b44943')
DARK = Palette('#eeeeeb','#bcbcb7','#4b4b48','#585855',(255,255,255,18),(255,255,255,23),
               '#72bc94','#86aee4','#d6a85f','#ed938b')


def palette(dark):
    return DARK if dark else LIGHT


class Tile:
    """One transparent, supersampled tile. Positions and font sizes are in DIP."""
    def __init__(self, width, scale, dark=False):
        self.width = width
        self.cx = width / 2
        self.size = (max(1, round(width*scale)), max(1, round(BAR_HEIGHT*scale)))
        self.ss = scale * 3
        self.c = palette(dark)
        self.image = Image.new('RGBA', (self.size[0]*3, self.size[1]*3))
        self.draw = ImageDraw.Draw(self.image)

    def p(self, value):
        return round(value*self.ss)

    def done(self):
        return self.image.resize(self.size, Image.Resampling.LANCZOS)

    def frame(self):
        self.box(FRAME_INSET,FRAME_TOP,self.width-FRAME_INSET,BAR_HEIGHT-FRAME_TOP,
                 FRAME_RADIUS,outline=self.c.track,weight=.7)

    def dot(self, x, y, color, radius=1.65):
        self.draw.ellipse(tuple(self.p(v) for v in (x-radius,y-radius,x+radius,y+radius)),fill=color)

    def box(self, x1, y1, x2, y2, radius, fill=None, outline=None, weight=.8):
        self.draw.rounded_rectangle(tuple(self.p(v) for v in (x1,y1,x2,y2)),
                                    radius=self.p(radius),fill=fill,outline=outline,
                                    width=max(1,self.p(weight)))

    def line(self, points, color, weight=1.3, closed=False):
        pixels = [(self.p(x),self.p(y)) for x,y in points]
        if closed:
            pixels.append(pixels[0])
        w = max(1,self.p(weight))
        self.draw.line(pixels,fill=color,width=w,joint='curve')
        r = (w-1)/2
        for x,y in (pixels[0],pixels[-1]):
            self.draw.ellipse((x-r,y-r,x+r,y+r),fill=color)

    def face(self, text, size, strong=False):
        name = 'seguisb.ttf' if strong else 'segoeui.ttf'
        if not text.isascii() and any(ord(c)>0x2fff for c in text):
            name = 'msyhbd.ttc' if strong else 'msyh.ttc'
        return font('C:/Windows/Fonts/'+name,max(1,self.p(size)))

    def measure(self, text, size, strong=False):
        return self.draw.textlength(text,font=self.face(text,size,strong))/self.ss

    def fit(self, text, width, size, strong=False, minimum=7):
        while size>minimum and self.measure(text,size,strong)>width:
            size -= .25
        return size

    def text(self, x, text, size=VALUE_SIZE, *, y=15, color=None, strong=True, width=None):
        if width is not None:
            size=self.fit(text,width,size,strong,minimum=5)
        face=self.face(text,size,strong)
        # Optical centering uses the visible cap height, independent of descenders
        # reserved by the font and of how many digits the number contains.
        ref=text if text=='—' or any(ord(c)>0x2fff for c in text) else 'H0'
        _,top,_,bottom=face.getbbox(ref,anchor='ls')
        self.draw.text((self.p(x),self.p(y)-round((top+bottom)/2)),text,
                       fill=color or self.c.value,font=face,anchor='ms')


def token_width(style):
    if style in ('01','05'):
        return 76
    if style=='10':
        return 70
    return 64 if style=='07' else 54


def item_width(kind, config):
    if kind=='opencodex_today':
        return token_width(config.get('style','10'))
    if kind=='weekly_quota':
        from quota_styles import quota_width
        return quota_width(config.get('quotaStyle','01'))
    return MODULE_WIDTH


def _pair(tile, label, value, style, ink):
    # Measure label and counter as a pair. "PVT 0" and "OCX 828K" have the
    # same inner gap, while the tile and its hit target keep a fixed width.
    short = style=='07'
    if short:
        label=label[:1]
    gap=9 if style=='05' else PAIR_GAP
    padding=3 if style=='05' else 0
    capacity=tile.width-(21 if style=='01' else 14)-gap-2*padding
    label_size=10 if short else LABEL_SIZE
    label_width=16 if short else min(tile.measure(label,label_size,True),22)
    value_size=tile.fit(value,capacity-label_width,VALUE_SIZE,True,minimum=9.5)
    value_width=tile.measure(value,value_size,True)
    room=capacity-value_width
    if not short:
        label_size=tile.fit(label,room,label_size,True,minimum=9)
        if tile.measure(label,label_size,True)>room:
            while len(label)>1 and tile.measure(label+'…',label_size,True)>room:
                label=label[:-1]
            label+='…'
        label_width=tile.measure(label,label_size,True)
    pair_width=label_width+gap+value_width+2*padding
    left=tile.cx-pair_width/2
    number=left+label_width+gap+padding+value_width/2
    if style=='01':
        tile.frame()
    if short:
        tile.box(left,7,left+16,23,8,tile.c.fill)
    if style=='05':
        tile.box(left+label_width+padding,6.5,left+pair_width,23.5,5,outline=tile.c.track)
    if style=='10':
        tile.line([(left,22),(left+label_width,22)],tile.c.track,1)
    tile.text(left+label_width/2,label,label_size,color=tile.c.label,y=15.35)
    tile.text(number,value,value_size,color=ink)
    # The indicator has its own slot between the two text runs. It can appear
    # or disappear without moving a glyph or touching the frame.
    return left+label_width+padding+gap/2


@raster_cache
def token_art(scale, label, value, style, dark=False):
    t=Tile(token_width(style),scale,dark)
    c=t.c
    ink=c.label if value=='—' else c.value
    mark_x=11
    if style in ('01','05','07','10'):
        mark_x=_pair(t,label,value,style,ink)
    elif style=='08' and value[-1:] in ('K','M','B'):
        unit=t.measure(value[-1],9.5,True)
        size=t.fit(value[:-1],30-unit,VALUE_SIZE,True)
        digits=t.measure(value[:-1],size,True)
        t.text(30-(unit+1)/2,value[:-1],size)
        t.text(30+(digits+1)/2,value[-1],9.5,y=16,color=c.label)
    else:
        if style=='03':
            t.box(6,5,48,25,10,outline=c.track)
        if style=='04':
            t.box(6,5,48,25,5,c.fill)
        if style=='06':
            t.line([(10,22.5),(44,22.5)],c.track,1)
        if style=='09':
            t.line([(7,10),(7,20)],c.label,1.5)
        t.text(30,value,color=ink,width=28)
    return t.done(),mark_x


@raster_cache
def module_image(scale,kind,value,dark=False):
    t=Tile(MODULE_WIDTH,scale,dark)
    ink=t.c.label
    if value.isdigit() and int(value)>99:
        value='99+'
    size=t.fit(value,17,12,True)
    width=t.measure(value,size,True)
    x=t.cx-(width+4)/2
    if kind in ('tasks_running','tasks_done'):
        t.box(x-5.5,9.5,x+5.5,20.5,5.5,outline=ink,weight=1.25)
        if kind=='tasks_running':
            t.line([(x,12),(x,15),(x+2,16.5)],ink)
        else:
            t.line([(x-2.5,15),(x-.8,16.8),(x+2.6,13.3)],ink)
    elif kind=='tasks_pending':
        t.box(x-4.5,9,x+4.5,21,1.9,outline=ink,weight=1.2)
        for y in (13.3,16.5):
            t.line([(x-1.6,y),(x+1.6,y)],ink,1)
    elif kind=='services':
        for y in (9.5,15.7):
            t.box(x-5.5,y,x+5.5,y+4.6,1.4,outline=ink,weight=1.1)
            t.line([(x-3,y+2.3),(x-2.9,y+2.3)],ink,1)
    else:
        for dx in (-5.5,.9):
            for y in (9.5,15.9):
                t.box(x+dx,y,x+dx+4.6,y+4.6,1.25,outline=ink,weight=1.1)
    t.text(t.cx+7.5,value,size,color=ink if value in ('0','—') else t.c.value)
    return t.done()


@lru_cache(maxsize=16)
def next_image(scale,dark=False):
    t=Tile(24,scale,dark)
    t.line([(10,11.5),(13.5,15),(10,18.5)],t.c.label,1.5)
    return t.done()


@lru_cache(maxsize=96)
def status_image(scale, dark, signal, unread, strength):
    """A dedicated in-cell slot, also used when two states coexist."""
    c=palette(dark)
    colors=[]
    if signal:
        color={'running':c.running,'amber':c.amber,'red':c.error,'confirmed':c.running}.get(signal)
        if color:
            colors.append((color,strength if signal=='running' else 1))
    if unread:
        colors.append((c.unread,1))
    size=(max(2,round(6*scale)),max(4,round(10*scale)))
    ss=4
    image=Image.new('RGBA',(size[0]*ss,size[1]*ss))
    draw=ImageDraw.Draw(image)
    half=max(2,round((1.4 if len(colors)>1 else 1.7)*scale*ss))
    for i,(color,opacity) in enumerate(colors):
        x=image.width//2
        y=round(image.height/2+((i-.5)*4.5*scale*ss if len(colors)>1 else 0))
        draw.ellipse((x-half,y-half,x+half-1,y+half-1),fill=color+f'{round(opacity*255):02x}')
    return image.resize(size,Image.Resampling.LANCZOS)


def preview(style,scale=3,value='736M',label='GPT',quota=False,activity=None,completed=False,five_hour=None):
    if quota:
        from quota_styles import quota_image
        return quota_image(scale,style,value,42 if five_hour is None else five_hour)
    image,mark_x=token_art(scale,label,value,style)
    if not activity and not completed:
        return image
    image=image.copy()
    mark=status_image(scale,False,'running' if activity else None,completed,activity or 1)
    image.alpha_composite(mark,(round(mark_x*scale-mark.width/2),round((image.height-mark.height)/2)))
    return image

"""Cached premultiplied-alpha toolbar. No host paint interception or screen capture."""
import ctypes as C
from ctypes import wintypes as W
import time
from functools import lru_cache
from PIL import Image, ImageChops, ImageDraw
from sidebar_styles import FRAME_INSET, FRAME_TOP, FRAME_RADIUS, next_image, palette, status_image
from tooltip_card import Header, upload


def from_mattes(black, white, size):
    delta=ImageChops.subtract(white,black).split()
    alpha=ImageChops.invert(ImageChops.lighter(ImageChops.lighter(delta[0],delta[1]),delta[2]))
    channels=[ImageChops.darker(c,alpha) for c in black.split()]
    # RGBa is already premultiplied; upload must not multiply it a second time.
    return Image.merge('RGBa',(*channels,alpha)).resize(size,Image.Resampling.BOX)


def retain_cell_hits(image, box, cells):
    """Give cells minimal alpha, leaving gaps free for dragging the host.

    Alpha 1/255 prevents native layered-window hit testing passing through the
    cards. White premultiplied (1,1,1,1) avoids a visible dark hit-area rectangle.
    """
    left,top,right,bottom=box
    mask=Image.new('L',image.size,0);draw=ImageDraw.Draw(mask)
    for _,x0,x1 in cells:
        lo,hi=max(left,x0),min(right,x1)
        if lo<hi:draw.rectangle((lo-left,0,hi-left-1,bottom-top-1),fill=1)
    *channels,alpha=image.split()
    added=ImageChops.subtract(mask,alpha)
    return Image.merge('RGBa',(*(ImageChops.add(c,added) for c in channels),ImageChops.lighter(alpha,mask)))


@lru_cache(maxsize=32)
def hover_tile_surface(width,height,scale,dark=False,framed=False):
    """A single inset wash, aligned with the host title-bar controls."""
    p=lambda n:round(n*scale*3)
    image=Image.new('RGBA',(width*3,height*3))
    dx,dy,radius=(FRAME_INSET,FRAME_TOP,FRAME_RADIUS) if framed else (2,2,6)
    ImageDraw.Draw(image).rounded_rectangle((p(dx),p(dy),width*3-1-p(dx),height*3-1-p(dy)),
                                           radius=p(radius),fill=palette(dark).hover)
    return image.resize((width,height),Image.Resampling.LANCZOS)


def render_region(owner,box,size):
    """Composite the same cached tiles for a whole frame or a small status update."""
    left,top,right,bottom=box
    bar=owner.bar
    scale=owner.scale*bar.zoom
    image=Image.new('RGBA',(right-left,bottom-top))
    items=owner.items
    hovered=getattr(owner,'hover_tile',None)
    strength=owner.mark_strength(time.monotonic())
    dark=owner.bar_dark
    draw=ImageDraw.Draw(image)
    middle=size[1]/2
    def framed(i):
        if i<0 or i>=len(items):return False
        kind=items[i]['type']
        return ((kind=='opencodex_today' and owner.config.get('style')=='01')
                or (kind=='weekly_quota' and owner.config.get('quotaStyle')=='02'))

    for n,(index,lo,hi) in enumerate(bar.regions()):
        if hi<=left or lo>=right or index>=len(items):
            continue
        # Keep dividers out of draggable positive spacing. Never stamp color
        # outside the input region, even with the tightest allowed gap.
        if n and lo-bar.cells[n-1][2]<=round(4*scale) and not (framed(index) or framed(bar.cells[n-1][0])):
            w=max(1,round(.65*scale))
            y=round(6*scale)
            draw.rectangle((lo-left,round(middle)-top-y,lo-left+w-1,round(middle)-top+y-1),
                           fill=palette(dark).line)
        if index<0:
            art,mark_x,signal,unread=next_image(scale,dark),None,None,False
        else:
            item=items[index]
            art,mark_x,signal,unread=owner.item_art(item,scale)
        _,start,end=bar.cells[n]
        cx=(start+end)/2
        x=round(cx-art.width/2)-left
        y=round(middle-art.height/2)-top
        if index>=0 and items[index]['id']==hovered:
            if framed(index):
                wash=hover_tile_surface(art.width,art.height,scale,dark,True)
                image.alpha_composite(wash,(x,y))
            else:
                wash=hover_tile_surface(hi-lo,size[1],scale,dark)
                image.alpha_composite(wash,(lo-left,-top))
        image.alpha_composite(art,(x,y))
        if signal or unread:
            mark=status_image(scale,dark,signal,unread,strength if signal=='running' else 1)
            image.alpha_composite(mark,(x+round(mark_x*scale-mark.width/2),round(middle-mark.height/2)-top))
    return retain_cell_hits(image.convert('RGBa'),box,bar.cells)


def print_client(owner,dc):
    """Serve WM_PRINTCLIENT from the current transparent toolbar on a solid matte."""
    if not owner.bar:
        return
    width,height=owner.bar.geometry[2:]
    image=render_region(owner,(0,0,width,height),(width,height)).convert('RGBA')
    target=Image.new('RGB',image.size,'#222222' if owner.bar_dark else '#f8f7f6')
    target.paste(image,mask=image.getchannel('A'))
    header=Header(C.sizeof(Header),width,-height,1,32,0,0,0,0,0,0)
    put=owner.win.g.SetDIBitsToDevice
    put.argtypes=[W.HDC,C.c_int,C.c_int,W.DWORD,W.DWORD,C.c_int,C.c_int,W.UINT,W.UINT,C.c_void_p,C.c_void_p,W.UINT]
    put(dc,0,0,width,height,0,0,0,height,target.tobytes('raw','BGRX'),C.byref(header),0)


def present(owner, box=None):
    if not owner.bar:return
    rect=W.RECT()
    if not owner.win.u.GetClientRect(owner.hwnd,C.byref(rect)):return
    size=(rect.right,rect.bottom)
    if min(size)<=0:return
    key=(owner.hwnd,owner.scale,size,owner.bar,owner.bar_dark)
    if getattr(owner,'alpha_surface_key',None)!=key:
        owner.alpha_surface=Image.new('RGBa',size)
        owner.alpha_surface_key=key;box=None
    if box is None:box=(0,0,*size)
    box=(max(0,box[0]),max(0,box[1]),min(size[0],box[2]),min(size[1],box[3]))
    if box[0]>=box[2] or box[1]>=box[3]:return
    patch=render_region(owner,box,size)
    owner.alpha_surface.paste(patch,box[:2])
    upload(owner.win,owner.hwnd,owner.alpha_surface)

"""Single- and dual-window quota styles for the horizontal toolbar."""
from sidebar_styles import BAR_HEIGHT, Tile
from ui_render import raster_cache

QUOTA_STYLES = {
    '01':'经典圆环','02':'进度圆环','03':'百分比胶囊','04':'圆角方章','05':'底部进度',
    '06':'电池余量','07':'五段刻度','08':'半圆仪表','09':'极简百分比','10':'侧边刻度',
    '11':'双周期卡片','12':'双横条','13':'双胶囊','14':'并排双环','15':'同心双环',
    '16':'双竖刻度','17':'颜色标签',
}
ALERT_COLOR = (194,76,69)
_WIDTHS = {'01':44,'02':70,'03':58,'04':44,'05':56,'06':68,'07':56,'08':64,'09':54,
           '10':60,'11':116,'12':116,'13':118,'14':120,'15':106,'16':122,'17':116}


def quota_width(style='01'):
    return _WIDTHS[style]


def quota_height(style='01'):
    return BAR_HEIGHT


def quota_value_color(value,normal):
    return ALERT_COLOR if isinstance(value,(int,float)) and value<20 else normal


def quota_label(value):
    if not isinstance(value,(int,float)):
        return '—'
    value=round(max(0,min(100,float(value))))
    return '100' if value==100 else f'{value}%'


def _percent(value):
    return None if value is None else max(0,min(100,float(value)))


def _ring(t,x,value,radius=7,weight=1.65,color=None):
    """The dark arc is the remaining quota, with twelve o'clock as the origin."""
    p=t.p
    box=(p(x-radius),p(15-radius),p(x+radius),p(15+radius))
    w=max(1,p(weight))
    t.draw.ellipse(box,outline=t.c.track,width=w)
    if value:
        t.draw.arc(box,270-3.6*value,270,fill=color or t.c.label,width=w)


def _track(t,x,width,value,ink):
    t.box(x,21.5,x+width,23,1,t.c.track)
    if value:
        t.box(x,21.5,x+max(.7,width*value/100),23,1,ink)


def _meter(t,x,value,ink):
    t.box(x-1,8,x+1,22,1,t.c.track)
    if value:
        t.box(x-1,22-max(.7,14*value/100),x+1,22,1,ink)


def _dual(t,style,weekly,five_hour,dark,marker):
    # Every variant preserves the same reading order: 5 hours, then week.
    c=t.c
    blue,green=('#90bbe2','#87c5a3') if dark else ('#497698','#407a5e')
    if style=='11':
        t.box(6,6.5,t.width-6,23.5,5,c.fill)
        t.line([(t.cx,10.5),(t.cx,19.5)],c.track,.85)
    if style=='15':
        _ring(t,16,weekly,9,1.65,c.label)
        _ring(t,16,five_hour,5.9,1.6,blue)
        if marker:
            t.dot(16,15,marker)
    for i,(name,value,accent) in enumerate((('5H',five_hour,blue),('周',weekly,green))):
        x=6+i*(t.cx-4)
        label_color=c.label
        ink=c.label if value is None else c.value
        y=15
        center=x+8
        if style=='11':
            if quota_value_color(value,ink)==ALERT_COLOR:
                ink=c.error
        elif style=='12':
            y=13
            _track(t,x+2,45,value,c.label)
        elif style=='13':
            t.box(x,7,x+50,23,8,accent+('32' if dark else '18'))
            center=x+10
            label_color=accent
        elif style=='14':
            # The period label lives inside its own ring; numbers stay outside.
            _ring(t,center,value,8.5,1.5,blue if not i else c.label)
        elif style=='15':
            center=34+i*36
            label_color=blue if not i else c.label
        elif style=='16':
            _meter(t,x+2,value,c.label)
            center=x+13
        elif style=='17':
            t.box(center-8,8,center+8,22,4,accent+('32' if dark else '18'))
            label_color=accent
        t.text(center,name,8 if style=='14' else 9,y=y,color=label_color)
        distance=18 if style=='15' else 29 if style in ('14','17') else 26
        if i and marker and style!='15':
            t.dot(center+distance-16,y,marker,1.45)
        t.text(center+distance,quota_label(value),11.5,
               y=y,color=ink,width=22 if style=='15' else 25)


@raster_cache
def quota_image(scale,style,value,five_hour=None,dark=False,signal=None):
    t=Tile(quota_width(style),scale,dark)
    c=t.c
    pct=_percent(value)
    valid=pct is not None
    digits=str(round(pct)) if valid else '—'
    text=digits+'%' if valid else digits
    ink=c.value if valid else c.label
    cx=t.cx
    marker={'amber':c.amber,'confirmed':c.running}.get(signal)
    # Keep the same spacing with and without a reset signal. No marker sits
    # on the arc, on the frame, or over a progress segment.
    dot=None
    if style>='11':
        _dual(t,style,pct,_percent(five_hour),dark,marker)
    elif style=='01':
        _ring(t,cx,100,10,1.3)
        t.text(cx,digits,10,color=ink,width=14)
        dot=(cx,21.2,1.25)
    elif style=='02':
        t.frame()
        size=t.fit(text,29,12.5,True)
        width=t.measure(text,size,True)
        ring_x=cx-(width+5)/2
        _ring(t,ring_x,pct,7.3,1.65)
        t.text(cx+9.8,text,size,color=ink)
        dot=(ring_x,15)
    elif style=='03':
        t.box(6,6.5,t.width-6,23.5,8.5,outline=c.track)
        t.text(cx+3,text,12,color=ink,width=31)
        dot=(12.5,15)
    elif style=='04':
        t.box(7,6,37,24,5,outline=c.track)
        t.text(cx+3,digits,11.5,color=ink,width=17)
        dot=(12.5,15)
    elif style=='05':
        t.text(cx+3,text,12,y=13,color=ink,width=32)
        _track(t,cx-18,36,pct,c.label)
        dot=(10.5,13)
    elif style=='06':
        t.box(7,10.5,23,19.5,2,outline=c.label,weight=1)
        t.line([(24.5,13.5),(24.5,16.5)],c.label,1.2)
        if pct:
            t.box(9,12.5,9+max(.6,12*pct/100),17.5,.6,c.label)
        t.text(48,text,12,color=ink,width=28)
        dot=(29.5,15)
    elif style=='07':
        t.text(cx+3,text,12,y=13,color=ink,width=32)
        dot=(10.5,13)
        for i in range(5):
            left=cx-16+i*6.75
            t.box(left,21,left+5,23,1,c.label if valid and pct>=20*(i+1) else c.track)
    elif style=='08':
        p=t.p
        bounds=(p(7),p(10),p(25),p(28))
        t.draw.arc(bounds,180,360,fill=c.track,width=max(1,p(1.8)))
        if pct:
            t.draw.arc(bounds,180,180+1.8*pct,fill=c.label,width=max(1,p(1.8)))
        t.text(43,text,12,color=ink,width=29)
        dot=(16,16.5)
    elif style=='09':
        t.text(cx+3,text,color=ink,width=32)
        dot=(10,15)
    elif style=='10':
        _meter(t,10,pct,c.label)
        t.text(37,text,color=ink,width=32)
        dot=(16,15)
    if marker and dot:
        t.dot(*dot[:2],marker,*dot[2:])
    return t.done()

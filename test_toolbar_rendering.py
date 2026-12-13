"""Pixel checks for the same in-frame artwork used by the Windows toolbar."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw
from quota_styles import QUOTA_STYLES, quota_image
from sidebar_plugin import SidebarPlugin, top_bar
from sidebar_styles import STYLES, preview, token_art
from sidebar_transparency import render_region


SCALES=(1,1.25,1.5,1.75,2,2.5)


def changes(a,b):
    # Compare composited pixels; transparent antialiasing has no visible RGB.
    def rgb(tile):
        return Image.alpha_composite(Image.new('RGBA',tile.size,'#f8f7f6'),tile).convert('RGB')
    diff=ImageChops.difference(rgb(a),rgb(b))
    return diff.point(lambda channel:255 if channel>8 else 0).getbbox()


class ToolbarRendering(unittest.TestCase):
    def test_token_font_and_baseline_do_not_depend_on_digits_or_provider(self):
        draw_text=ImageDraw.ImageDraw.text
        def record(draw,xy,text,*args,**kwargs):
            if text[0].isdigit():
                metrics.add((kwargs['font'].size,xy[1]))
            return draw_text(draw,xy,text,*args,**kwargs)

        with patch.object(ImageDraw.ImageDraw,'text',record):
            for s in SCALES:
                metrics=set()
                for style in STYLES:
                    for label,value in [('OCX','288K'),('PVT','10M'),('GPT','729M'),
                                        ('SKG','0'),('GPT','9M'),('GPT','999B')]:
                        # Bypass the raster cache to inspect the actual drawing calls.
                        token_art.__wrapped__(s,label,value,style)
                self.assertEqual(len(metrics),1,(s,metrics))

    def test_counter_changes_keep_label_and_indicator_in_place(self):
        for s in SCALES:
            for style in ('01','05','07','10'):
                base,center=token_art(s,'OCX','0',style)
                for value in ('—','999','1K','10M','288K','999M'):
                    with self.subTest(scale=s,style=style,value=value):
                        tile,mark=token_art(s,'OCX',value,style)
                        self.assertEqual(center,mark)
                        self.assertEqual(tile.size,base.size)
                        self.assertGreater(changes(base,tile)[0],round(mark*s))

    def test_indicator_does_not_move_text_or_touch_frame(self):
        for s in SCALES:
            for label,value in [('PVT','0'),('PVT','10M'),('OCX','288K'),('GPT','729M'),
                                ('OCX','888M'),('GPT','—')]:
                base,center=token_art(s,label,value,'01')
                for active,unread in ((1,False),(None,True),(1,True)):
                    with self.subTest(scale=s,label=label,value=value,active=active,unread=unread):
                        tile=preview('01',s,value,label,activity=active,completed=unread)
                        box=changes(base,tile)
                        self.assertIsNotNone(box)
                        x,y,r,b=box
                        self.assertLessEqual(abs((x+r)/2-center*s),1)
                        self.assertLessEqual(abs((y+b)/2-15*s),1)
                        self.assertLessEqual(r-x,round(s*5)+1)
                        self.assertGreaterEqual(min(y,base.height-b),round(9*s))
                        self.assertLess(base.crop(box).getchannel('A').getextrema()[1],64)

    def test_reset_marker_is_inside_empty_center_of_ring(self):
        for s in SCALES:
            for value in (None,0,9,73,100):
                for dark in (False,True):
                    with self.subTest(scale=s,value=value,dark=dark):
                        base=quota_image(s,'02',value,dark=dark)
                        for marker in ('amber','confirmed'):
                            box=changes(base,quota_image(s,'02',value,dark=dark,signal=marker))
                            self.assertIsNotNone(box)
                            x,y,r,b=box
                            self.assertGreater(x,11*s)
                            self.assertLess(r,32*s)
                            self.assertLessEqual(abs((y+b)/2-15*s),1)
                            self.assertLessEqual(max(r-x,b-y),5*s+1)
                            self.assertLess(base.crop(box).getchannel('A').getextrema()[1],64)

    def test_all_styles_keep_indicators_inside_their_tile(self):
        for style in STYLES:
            a=preview(style,2)
            b=preview(style,2,activity=.8,completed=True)
            x,y,r,h=changes(a,b)
            self.assertGreaterEqual(min(x,a.width-r,y,a.height-h),10,style)
        for style in QUOTA_STYLES:
            a=quota_image(2,style,100,99)
            b=quota_image(2,style,100,99,signal='amber')
            x,y,r,h=changes(a,b)
            self.assertGreaterEqual(min(x,a.width-r,y,a.height-h),10,style)

    def bar(self,scale,gap):
        p=SidebarPlugin.__new__(SidebarPlugin)
        items=[dict(id=k,provider=k,label=k,type='opencodex_today',gapAfter=gap) for k in ('PVT','OCX','GPT')]
        items.append(dict(id='q',type='weekly_quota'))
        p.config=dict(items=items,style='01',quotaStyle='02',activityEnabled=True)
        p.compact_rows=SimpleNamespace(hidden=set())
        p.scale=scale;p.bar=top_bar(items,p.config,round(1150*scale),scale)
        p.valid=lambda:True;p.data={'remaining':73}
        p.reset_signals=SimpleNamespace(view=lambda:{'state':'signal'})
        p.row_usage=lambda item:{'totalTokens':828000}
        p.indicators=lambda key:(True,True)
        p.chain_health=lambda key:(None,None)
        p.hover_tile='OCX'
        p.mark_strength=lambda now:.8
        return p

    def test_clipped_pulse_matches_full_frame_at_tight_spacing(self):
        for scale in SCALES:
            for gap in (-10,-2,5):
                with self.subTest(scale=scale,gap=gap):
                    p=self.bar(scale,gap)
                    size=p.bar.geometry[2:]
                    whole=render_region(p,(0,0,*size),size)
                    _,left,right=p.bar.cells[1]
                    rect=(left,round(10*scale)-1,right,round(20*scale)+1)
                    patch=render_region(p,rect,size)
                    self.assertEqual(whole.crop(rect).tobytes(),patch.tobytes())
                    self.assertEqual(p.bar.hit((left+right)//2),1)

    def test_disabling_activity_clears_cached_token_marks(self):
        p=self.bar(2,-2)
        p.cached_indicator_map={'GPT':((True,True),('amber',None))}
        p.config['activityEnabled']=False
        art,mark,signal,unread=p.item_art(p.items[2],2)
        self.assertEqual((mark,signal,unread),(None,None,False))
        self.assertEqual(art.tobytes(),preview('01',2,'828K','GPT').tobytes())


if __name__=='__main__':
    unittest.main()

"""Real Tk controls -> isolated saved config -> real native child geometry."""
import copy,ctypes as C,json,tempfile,unittest
from ctypes import wintypes as W
from pathlib import Path
from unittest.mock import patch
from sidebar_data import load_config,save_config,validate_config,GAP_MIN,GAP_MAX
from sidebar_manager import Manager
from sidebar_plugin import SidebarPlugin,top_bar
from native_badge import Win


class SpacingTests(unittest.TestCase):
    def release_test_badge(self,badge):
        # The test shares a Python process and message queue with the popup tests.
        # Close only this host's resources, leaving no stale window procedure.
        with patch.object(badge.win.u,'PostQuitMessage'):
            badge.close()
        self.assertTrue(badge.win.k.CloseHandle(badge.mutex))
        unregister=badge.win.u.UnregisterClassW
        unregister.argtypes=[W.LPCWSTR,W.HINSTANCE]
        self.assertTrue(unregister('CodexQuotaNativeV2',badge.win.instance))

    def test_signed_bounds_apply_to_global_and_individual_spacing(self):
        base=load_config()
        for gap in (GAP_MIN,-4,0,20,GAP_MAX):
            config=copy.deepcopy(base);config['gap']=gap
            for item in config['items']:item['gapAfter']=gap
            self.assertEqual(validate_config(config)['gap'],gap)
        for field in ('global','individual'):
            for gap in (GAP_MIN-1,GAP_MAX+1):
                config=copy.deepcopy(base)
                if field=='global':config['gap']=gap
                else:config['items'][0]['gapAfter']=gap
                with self.assertRaises(ValueError):validate_config(config)

    def test_negative_overlap_hit_areas_choose_nearest_icon(self):
        b=SidebarPlugin.__new__(SidebarPlugin)
        b.config={'items':[{'id':str(i),'type':'opencodex_today','gapAfter':GAP_MIN} for i in range(3)]}
        from types import SimpleNamespace
        b.compact_rows=SimpleNamespace(hidden=set())
        b.bar=top_bar(b.items,b.config,1000,1)
        self.assertEqual(b.index_at(64),0)
        self.assertEqual(b.index_at(65),1)
        for i,lo,hi in b.bar.cells:self.assertEqual(b.index_at((lo+hi)//2),i)

    def test_uniform_change_and_save_update_every_row_and_native_layout(self):
        fixture=load_config();fixture['gap']=0
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'config.json'
            with patch('sidebar_data.CONFIG',path),patch('sidebar_plugin.CONFIG',path):
                save_config(fixture)
                w=Win();host=w.u.CreateWindowExW(0x08000080,'STATIC','Spacing acceptance host',0x90000000,
                                               -20000,-20000,2200,1600,None,None,w.instance,None)
                self.assertTrue(host)
                self.addCleanup(w.u.DestroyWindow,host)
                b=SidebarPlugin(host)
                self.addCleanup(self.release_test_badge,b)
                with patch.object(Manager,'reveal'),patch('tkinter.Tk.deiconify'):
                    m=Manager();m.root.update()
                w.u.KillTimer(b.controller,1);w.u.KillTimer(b.controller,2)
                widths=[]
                try:
                    for gap in (20,-4,GAP_MIN):
                        m.gap.set(gap)
                        self.assertTrue(all(value.get()==gap for _,value in m.rows))
                        with patch('sidebar_manager.sidebar_startup.set_enabled'),patch('sidebar_manager.notify_sidebar',return_value=True):
                            self.assertTrue(m.save())
                        saved=load_config()
                        self.assertEqual(saved['gap'],gap)
                        self.assertTrue(all(row['gapAfter']==gap for row in saved['items']))
                        b.reload_config();b.layout()
                        self.assertEqual(b.geometry[3],round(30*b.scale))
                        rect=W.RECT();w.u.GetWindowRect(b.hwnd,C.byref(rect))
                        self.assertEqual(rect.bottom-rect.top,b.geometry[3])
                        self.assertEqual(rect.right-rect.left,b.geometry[2])
                        widths.append(b.geometry[2])
                        for i,lo,hi in b.bar.cells:
                            self.assertEqual(b.index_at((lo+hi)//2),i)
                    self.assertGreater(widths[0],widths[1]);self.assertGreater(widths[1],widths[2])
                    # Typing a minus sign must not interrupt the user or save an
                    # invalid config before the digits have been entered.
                    before=path.read_bytes()
                    with patch('sidebar_manager.messagebox.showerror') as error:
                        m.gap.set('-');error.assert_not_called()
                        with patch('sidebar_manager.sidebar_startup.set_enabled'):
                            self.assertFalse(m.save())
                        error.assert_called_once()
                    self.assertEqual(path.read_bytes(),before)
                    print(json.dumps({'gaps':[20,-4,GAP_MIN],'nativePixelWidths':widths,'allRowsSynchronized':True}))
                finally:m.dirty=False;m.root.destroy()


if __name__=='__main__':unittest.main()

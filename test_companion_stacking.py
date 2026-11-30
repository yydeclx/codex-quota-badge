"""Shared child-window ordering must converge rather than fight each heartbeat."""
import ctypes as C
from ctypes import wintypes as W
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from native_badge import Badge, Win, raise_child_above_host_content
from composer_usage import ComposerUsage
from sidebar_plugin import SidebarPlugin


class StackingTests(unittest.TestCase):
    def make(self, order):
        order=list(order)
        def previous(hwnd,kind):
            index=order.index(hwnd)
            return order[index-1] if index else None
        def move(hwnd,*args):
            order.remove(hwnd);order.insert(0,hwnd);return True
        u=SimpleNamespace(GetParent=lambda h:10,IsWindow=lambda h:True,
                          IsWindowVisible=lambda h:True,GetWindow=Mock(side_effect=previous),
                          SetWindowPos=Mock(side_effect=move))
        b=Badge.__new__(Badge);b.win=SimpleNamespace(u=u);b.hwnd=11;b.target=10
        c=ComposerUsage(b,None);c.host=10;c.window=12;c.popup=13;c.open=True;b.composer_usage=c
        return b,c,u,order

    def test_sidebar_summary_and_detail_settle_above_renderer(self):
        for order in ([13,12,11,99],[11,13,12,99],[12,11,13,99],[99,13,12,11],[13,99,12,11]):
            b,c,u,current=self.make(order)
            for _ in range(3):b.ensure_child_front();c.ensure_front()
            calls=u.SetWindowPos.call_count
            for _ in range(30):b.ensure_child_front();c.ensure_front()
            self.assertEqual(u.SetWindowPos.call_count,calls)
            self.assertLess(current.index(13),current.index(12))
            self.assertEqual(current[-1],99)

    def test_repair_failure_retries_and_parent_mismatch_is_ignored(self):
        b,c,u,_=self.make([99,11,13,12]);u.SetWindowPos.side_effect=None;u.SetWindowPos.return_value=False
        b.ensure_child_front();b.ensure_child_front();self.assertEqual(u.SetWindowPos.call_count,2)
        u.GetParent=lambda h:20;u.SetWindowPos.reset_mock();b.ensure_child_front();u.SetWindowPos.assert_not_called()

    def test_own_events_and_host_reorder_do_not_wake_navigation(self):
        b=SidebarPlugin.__new__(SidebarPlugin);b.win=Mock();b.target=10;b.hwnd=11;b.power_ready=True;b.closing=False;b.test_host=False
        b.composer_usage=Mock(window=12,popup=13);b.composer_usage_enabled=lambda:True;b.composer_foreground=lambda:True
        b.arm_composer_wake=Mock();b.win.u.GetAncestor.return_value=10
        with patch.object(Badge,'window_event'):
            for hwnd in (11,12,13,10):b.window_event(None,0x8004,hwnd,0,0,0,0)
            b.composer_usage.navigation_hint.assert_not_called()
            b.window_event(None,0x8005,99,-4,0,0,0)
            b.composer_usage.navigation_hint.assert_called_once()

    def test_real_child_windows_converge_and_recover_renderer_reorder(self):
        w=Win();u=w.u
        host=u.CreateWindowExW(0,'STATIC','isolated stacking test',0,0,0,300,300,None,None,w.instance,None)
        children=[]
        try:
            self.assertTrue(host)
            for label in ('renderer','sidebar','summary','detail'):
                h=u.CreateWindowExW(0,'STATIC',label,0x40000000,0,0,20,20,host,None,w.instance,None)
                self.assertTrue(h);children.append(h)
            renderer,sidebar,summary,detail=children
            def settle():
                moves=0
                for _ in range(10):
                    moves+=raise_child_above_host_content(u,sidebar,host,(summary,detail))
                    moves+=raise_child_above_host_content(u,summary,host,(sidebar,detail))
                    moves+=raise_child_above_host_content(u,detail,host,(sidebar,))
                return moves
            settle()
            self.assertEqual(settle(),0)
            u.SetWindowPos(renderer,0,0,0,0,0,0x13)
            self.assertGreater(settle(),0)
            self.assertEqual(settle(),0)
            self.assertNotEqual(u.GetWindow(sidebar,3),renderer)
        finally:
            if host:u.DestroyWindow(host)


if __name__=='__main__':unittest.main()

"""AppKit UI. All Cocoa calls run on the main thread, never in the readers."""
from dataclasses import replace
import os
import time

from mac_model import (ACCOUNTS, POSITIONS, Display, Monitor, Rect, display,
                       front_window, panel_frame)
from version import PLUGIN_VERSION

DEMO = Display("示例 72%", "周剩 72%", ("GPT 2M", "OCX 354K"),
               ("示例数据 · 未读取账号", "本周剩余   72%", "5 小时剩余   93%",
                "GPT   2,012,800", "OCX   354,000"), False)


def is_host(bundle, name):
    bundle = (bundle or "").lower()
    if bundle:
        return bundle in ("com.openai.chat", "com.openai.chatgpt", "com.openai.codex")
    return name in ("ChatGPT", "Codex")


def screen_rect(frame):
    return Rect(frame.origin.x, frame.origin.y, frame.size.width, frame.size.height)


def host_bounds(appkit, quartz):
    app = appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
    if not app or not is_host(app.bundleIdentifier(), app.localizedName()):
        return None, [], []
    screens = appkit.NSScreen.screens()
    if not screens:
        return None, [], []
    primary = screen_rect(screens[0].frame())
    options = quartz.kCGWindowListOptionOnScreenOnly | quartz.kCGWindowListExcludeDesktopElements
    rows = quartz.CGWindowListCopyWindowInfo(options, quartz.kCGNullWindowID)
    # Consume geometry and process IDs only. Never inspect or persist window titles.
    floating = []
    host = front_window(rows or (), app.processIdentifier(), primary.y+primary.h, floating)
    return host, [screen_rect(s.visibleFrame()) for s in screens], floating


class Companion:
    def __init__(self, kit, quartz, target, config, prefs, demo=False):
        self.kit, self.quartz, self.target = kit, quartz, target
        self.prefs, self.demo = prefs, demo
        self.monitor = Monitor(config, prefs.account)
        self.status = kit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            kit.NSVariableStatusItemLength)
        self.status.button().setFont_(kit.NSFont.monospacedDigitSystemFontOfSize_weight_(
            12, kit.NSFontWeightMedium))
        self.panel = kit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (220, 26)), kit.NSWindowStyleMaskNonactivatingPanel,
            kit.NSBackingStoreBuffered, False)
        self.panel.setReleasedWhenClosed_(False)
        self.panel.setOpaque_(False)
        self.panel.setBackgroundColor_(kit.NSColor.clearColor())
        self.panel.setLevel_(kit.NSFloatingWindowLevel)
        self.panel.setHidesOnDeactivate_(False)
        self.panel.setHasShadow_(True)
        self.panel.setIgnoresMouseEvents_(True)
        self.panel.setCollectionBehavior_(kit.NSWindowCollectionBehaviorCanJoinAllSpaces |
                                          kit.NSWindowCollectionBehaviorFullScreenAuxiliary)
        self.glass = kit.NSVisualEffectView.alloc().initWithFrame_(((0, 0), (220, 26)))
        self.glass.setMaterial_(kit.NSVisualEffectMaterialPopover)
        self.glass.setBlendingMode_(kit.NSVisualEffectBlendingModeBehindWindow)
        self.glass.setState_(kit.NSVisualEffectStateActive)
        self.glass.setWantsLayer_(True)
        self.glass.layer().setCornerRadius_(9)
        self.glass.layer().setMasksToBounds_(True)
        self.panel.setContentView_(self.glass)
        self.fields = []
        for weight in (kit.NSFontWeightSemibold, kit.NSFontWeightMedium):
            label = kit.NSTextField.labelWithString_("")
            label.setFont_(kit.NSFont.monospacedDigitSystemFontOfSize_weight_(12, weight))
            self.glass.addSubview_(label)
            self.fields.append(label)
        self.rendered = self.last_panel = None
        self.next_read = 0
        self.warning = ""
        self.actions = {}
        self.tracking = False

    def line(self, menu, text, action=None, checked=False, key=""):
        item = self.kit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            text, "choose:" if action else None, key)
        if action:
            tag = len(self.actions)+1
            self.actions[tag] = action
            item.setTag_(tag)
            item.setTarget_(self.target)
            item.setState_(1 if checked else 0)
        else:
            item.setEnabled_(False)
        menu.addItem_(item)
        return item

    def submenu(self, parent, name):
        menu = self.kit.NSMenu.alloc().initWithTitle_(name)
        menu.setAutoenablesItems_(False)
        item = self.line(parent, name)
        item.setSubmenu_(menu)
        item.setEnabled_(True)
        return menu

    def build_menu(self, view):
        k = self.kit
        self.actions = {}
        menu = k.NSMenu.alloc().initWithTitle_("Codex Quota Badge")
        menu.setAutoenablesItems_(False)
        menu.setDelegate_(self.target)
        for text in view.details:
            self.line(menu, text)
        if self.warning:
            self.line(menu, self.warning)
        menu.addItem_(k.NSMenuItem.separatorItem())
        if not self.demo:
            self.line(menu, "立即刷新", ("refresh", None), key="r")
            sources = self.submenu(menu, "额度来源")
            for mode, name in ACCOUNTS.items():
                self.line(sources, name, ("account", mode), self.prefs.account == mode)
        places = self.submenu(menu, "浮条位置")
        for code, name in POSITIONS.items():
            self.line(places, name, ("position", code), self.prefs.position == code)
        places.addItem_(k.NSMenuItem.separatorItem())
        for name, dx, dy in (("左移", -12, 0), ("右移", 12, 0), ("上移", 0, -8), ("下移", 0, 8)):
            self.line(places, name, ("move", (dx, dy)))
        self.line(places, f"偏移   {self.prefs.dx:+d}, {self.prefs.dy:+d} pt")
        self.line(places, "恢复默认位置", ("position", "top-right"))
        self.line(menu, "精简浮条", ("compact", not self.prefs.compact), self.prefs.compact)
        menu.addItem_(k.NSMenuItem.separatorItem())
        self.line(menu, f"退出额度显示   v{PLUGIN_VERSION}", ("quit", None), key="q")
        self.status.setMenu_(menu)

    def choose(self, tag):
        kind, value = self.actions[tag]
        if kind == "quit":
            self.kit.NSApplication.sharedApplication().terminate_(None)
            return
        if kind == "refresh":
            self.monitor.refresh()
            self.next_read = 0
            return
        if kind == "move":
            self.prefs = self.prefs.move(*value)
        elif kind == "position":
            self.prefs = replace(self.prefs, position=value, dx=0, dy=0)
        else:
            self.prefs = replace(self.prefs, **{kind: value})
        if kind == "account":
            self.monitor.select(value)
            self.next_read = 0
        if not self.demo:
            try:
                self.prefs.save()
                self.warning = ""
            except OSError:
                self.warning = "无法写入位置设置，本次更改仅在退出前生效"
        self.rendered = self.last_panel = None
        self.tick()

    def place(self, view, host, screens, floating=()):
        parts = list(view.tokens[:2])
        if view.quota:
            parts.insert(0, view.quota)
        if self.prefs.compact:
            parts = parts[:1]
        if self.demo and parts:
            parts[0] = "示例  "+parts[0]
        key = (view, self.prefs, host, tuple(screens), tuple(floating))
        if self.last_panel == key:
            return
        self.last_panel = key
        while host and parts:
            first, more = self.fields
            first.setStringValue_(parts[0])
            first.setTextColor_(self.kit.NSColor.systemOrangeColor() if view.low
                                else self.kit.NSColor.labelColor())
            more.setStringValue_("   ·   ".join(parts[1:]))
            more.setTextColor_(self.kit.NSColor.secondaryLabelColor())
            width = 10
            for field in self.fields:
                field.sizeToFit()
                size = field.frame().size
                field.setFrameOrigin_((width, round((26-size.height)/2)))
                if field.stringValue():
                    width += round(size.width)+10
            frame = panel_frame(host, screens, self.prefs, width)
            if frame:
                if any(rect.w and rect.h for rect in (frame.intersect(f) for f in floating)):
                    break
                self.panel.setFrame_display_(((frame.x, frame.y), (frame.w, frame.h)), True)
                if not self.panel.isVisible():
                    self.panel.orderFrontRegardless()
                return
            parts.pop()
        self.panel.orderOut_(None)

    def tick(self):
        if self.tracking:
            return
        clock = time.monotonic()
        if clock >= self.next_read:
            self.next_read = clock+1
            if not self.demo:
                self.monitor.tick()
            new = DEMO if self.demo else display(self.monitor)
            if new != self.rendered:
                self.status.button().setTitle_(new.status)
                self.status.button().setToolTip_("\n".join(new.details))
                self.build_menu(new)
                self.rendered = new
        if self.rendered is not None:
            host, screens, floating = None, [], []
            if self.prefs.position != "menu":
                try:
                    host, screens, floating = host_bounds(self.kit, self.quartz)
                except Exception:
                    # The status item remains usable when window metadata is unavailable.
                    pass
            self.place(self.rendered, host, screens, floating)


def launch(config, prefs, *, demo=False, smoke=False, ready_fd=None):
    import AppKit as kit
    import Foundation
    import Quartz
    import objc

    class QuotaMenuTarget(Foundation.NSObject):
        @objc.IBAction
        def choose_(self, sender):
            self.controller.choose(sender.tag())

        @objc.typedSelector(b"v@:@")
        def menuWillOpen_(self, menu):
            self.controller.tracking = True

        @objc.typedSelector(b"v@:@")
        def menuDidClose_(self, menu):
            self.controller.tracking = False
            self.controller.next_read = 0

        @objc.typedSelector(b"v@:@")
        def heartbeat_(self, timer):
            self.controller.tick()
            self.ticks += 1
            if self.ready is not None:
                try:
                    os.write(self.ready, b"1")
                except OSError:
                    kit.NSApplication.sharedApplication().terminate_(None)
                finally:
                    os.close(self.ready)
                    self.ready = None

    app = kit.NSApplication.sharedApplication()
    app.setActivationPolicy_(kit.NSApplicationActivationPolicyAccessory)
    if not kit.NSScreen.screens():
        raise RuntimeError("需要已登录的 macOS 图形桌面")
    target = QuotaMenuTarget.alloc().init()
    target.ready = ready_fd
    target.ticks = 0
    ui = Companion(kit, Quartz, target, config, prefs, demo or smoke)
    target.controller = ui
    ui.tick()
    timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.35, target, "heartbeat:", None, True)
    timer.setTolerance_(0.06)
    if smoke:
        # No gateway, login, window names or real usage required.
        try:
            Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
                Foundation.NSDate.dateWithTimeIntervalSinceNow_(1.2))
            if target.ticks < 2:
                raise RuntimeError("AppKit 周期刷新未触发")
        finally:
            timer.invalidate()
        frame = screen_rect(kit.NSScreen.screens()[0].visibleFrame())
        ui.prefs = replace(prefs, position="top-right", dx=0, dy=0)
        ui.place(DEMO, frame, [frame])
        if (not ui.panel.isVisible() or not ui.status.menu().numberOfItems()
                or ui.status.button().title() != DEMO.status):
            raise RuntimeError("原生菜单或浮条创建失败")
        ui.place(DEMO, None, [])
        if ui.panel.isVisible():
            raise RuntimeError("浮条未能隐藏")
        kit.NSStatusBar.systemStatusBar().removeStatusItem_(ui.status)
        print("AppKit 菜单栏、定时刷新、浮条显示和隐藏检查通过")
        return
    app.run()

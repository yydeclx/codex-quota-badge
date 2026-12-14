"""Configurable Windows title bar companion, data adapters and management."""
import ctypes as C
from ctypes import wintypes as W
import datetime as dt
from dataclasses import dataclass
import json
import os
import queue
import threading
import time
from native_badge import Badge, write_runtime_json
from sidebar_styles import BAR_HEIGHT, item_width
from sidebar_data import CONFIG, load_config, save_config, fetch_usage, item_usage, compact_tokens, sync_provider_items, composer_enabled, known_total
from tooltip_card import LayeredSurface, render_usage_card, upload
from composer_usage import ANCHOR_READY, ANCHOR_WAKE_TIMER, FADE_TIME, POPUP_TRAVEL, animations_enabled, ease

from version import PLUGIN_VERSION

TOOLTIP_MOTION_TIMER = 4  # controller window only

# The Windows client draws a 36 DIP title bar in its client area. Keep the
# menu through Help, the three caption buttons and the resize edge free.
MENU_END, CAPTION_BUTTONS, BAR_START = 304, 146, 334
NEXT_PAGE = -2


@dataclass(frozen=True)
class TopBar:
    geometry: tuple
    cells: tuple  # (item index, left, right) in badge client pixels
    zoom: float
    page: int
    pages: int

    def regions(self):
        """Split overlapping padding once for hover, hit testing and dividers."""
        for n,(index,left,right) in enumerate(self.cells):
            if n:
                left=max(left,(self.cells[n-1][2]+left)//2)
            if n+1<len(self.cells):
                right=min(right,(right+self.cells[n+1][1])//2)
            yield index,left,right

    def hit(self,x,default=-1):
        return next((i for i,left,right in self.regions() if left<=x<right),default)


def top_bar(items,config,client_width,scale,page=0):
    available=client_width-round(MENU_END*scale)-round(CAPTION_BUTTONS*scale)
    if not items or available<round(40*scale):return None
    widths=[item_width(i['type'],config) for i in items]
    gaps=[i.get('gapAfter',0) for i in items]
    full=sum(widths)+sum(gaps[:-1])
    # Keep the text readable in a narrow window. Only show a page control
    # when the whole row cannot fit, even at the compact scale.
    pages=[[]]
    if full*scale*.8<=available:
        pages[0]=list(range(len(items)))
    else:
        used=0
        for i,width in enumerate(widths):
            add=width+(gaps[i-1] if used else 0)
            if used and (used+add+24)*scale*.8>available:
                pages.append([]);used=0;add=width
            pages[-1].append(i)
            used+=add
    page=page%len(pages)
    indices=pages[page]
    total=sum(widths[i] for i in indices)+sum(gaps[i] for i in indices[:-1])
    if len(pages)>1:total+=24
    zoom=min(1.,available/(total*scale))
    unit=scale*zoom
    cells=[];cursor=0
    for i in indices:
        cells.append((i,round(cursor*unit),round((cursor+widths[i])*unit)))
        cursor+=widths[i]+gaps[i]
    width=round(total*unit)
    if len(pages)>1:cells.append((NEXT_PAGE,cells[-1][2],width))
    x=max(round(MENU_END*scale),min(round((BAR_START+config.get('horizontalOffset',0))*scale),
                                  client_width-round(CAPTION_BUTTONS*scale)-width))
    return TopBar((x,round(config.get('topOffset',3)*scale),width,round(BAR_HEIGHT*scale)),
                  tuple(cells),zoom,page,len(pages))

def breathing_level(now):
    """Return a restrained, smooth activity alpha for the running mark."""
    phase=(float(now)%2.0)/2.0
    # Periodic smootherstep easing keeps the first and second derivatives
    # continuous at both endpoints. This avoids visible alpha steps on the
    # tiny antialiased mark while leaving a short, natural dwell at each end.
    x=phase*2 if phase<.5 else (phase-.5)*2
    eased=x*x*x*(x*(x*6-15)+10)
    smooth=eased if phase<.5 else 1-eased
    return .67+.23*smooth


class SidebarPlugin(Badge):
    per_pixel_alpha=True
    bar=None
    bar_page=0
    bar_dark=False
    bar_motion=True

    def __init__(self,test_host=None):
        from sidebar_activity import ProviderActivity
        self.config=load_config()
        self.activity=ProviderActivity(history_path=None if test_host else CONFIG.with_name('connection-history.json'),enabled=self.config.get('realtimeMetricsEnabled',True))
        from sidebar_telemetry import Telemetry
        self.telemetry=Telemetry()
        from gateway_patch import PatchMaintenance
        self.gateway_patch=PatchMaintenance()
        from sidebar_modules import Modules,AccountQuotaHistory
        self.modules=Modules();self.quota_history=AccountQuotaHistory();self.next_snapshot=0
        self.quota_generation=0
        from sidebar_options import CompactRows,QuotaAlert
        self.compact_rows=CompactRows();self.quota_alert=QuotaAlert(CONFIG.with_name('quota-alert-state.json'))
        from reset_signals import ResetSignals
        self.reset_signals=ResetSignals(CONFIG.with_name('reset-signals.json'));self.reset_signals.nextPoll=max(self.reset_signals.nextPoll,time.time()+15);self.reset_signal_results=queue.Queue()
        self.last_mark_strength=None
        self.config_stamp=CONFIG.stat().st_mtime_ns
        self.config_error=None
        self.usage,self.usage_error=self.restore_last_usage() if not test_host else (None,None)
        self.usage_busy=False
        self.usage_results=queue.Queue()
        self.next_usage=0
        self.week_usage=None;self.week_error=None;self.month_usage=None;self.month_error=None;self.month_busy=False;self.next_month=time.time()+30;self.month_results=queue.Queue()
        self.gpt_active_state=None;self.gpt_active_count=0;self.gpt_boundary_due=0;self.gpt_boundary_active=False;self.last_gpt_boundary_refresh=0;self.gpt_active_since=0
        self.boundary_busy=False;self.boundary_results=queue.Queue();self.last_complete_sample=0
        self.pending_settlement=None
        self.next_maintenance=0
        self.next_update_check=time.time()+60;self.update_busy=False;self.update_check_seconds=21600;self.update_results=queue.Queue()
        cycle=self.quota_history.view() or {};self.last_quota_remaining=cycle.get('lastRemaining')
        self.hover_item=None
        from composer_usage import ComposerUsage
        from session_usage_view import SessionUsageMonitor
        self.composer_usage=ComposerUsage(self,SessionUsageMonitor(
            follow_visible=True,on_result=self.schedule_composer_refresh))
        super().__init__(test_host)
        self.refresh_usage()
        # Monthly history is secondary to the badge and is fetched by the
        # heartbeat after the startup grace period.
        self.refresh_reset_signals()
        self.check_for_update()
        self.power_ready=True
        self.sync_power_mode()

    @property
    def items(self):
        return [i for i in self.config['items'] if i['type']!='session_usage' and i.get('enabled',True) and i['id'] not in self.compact_rows.hidden]

    def composer_usage_enabled(self):
        # A child HWND still paints over the page; it is not a composer DOM slot.
        # Never substitute that surface when the inline bridge is unavailable.
        return False

    def inline_composer_owns_target(self):
        if not getattr(self,'target',None) or getattr(self,'test_host',None):return False
        root=os.environ.get('LOCALAPPDATA')
        if not root:return False
        now=time.monotonic()
        if now>=getattr(self,'next_inline_lease_read',0):
            from pathlib import Path
            self.next_inline_lease_read=now+.5
            self.inline_lease={}
            try:
                with (Path(root)/'CodexComposerInline'/'lease.json').open(encoding='utf-8') as f:
                    lease=json.loads(f.read(1024))
                if isinstance(lease,dict):self.inline_lease=lease
            except (OSError,ValueError):pass
        lease=self.inline_lease
        expiry=lease.get('expires')
        if type(expiry) not in (int,float) or not 0<expiry-time.time()<=8:return False
        pid=W.DWORD()
        return bool(self.win.u.GetWindowThreadProcessId(self.target,C.byref(pid)) and pid.value==lease.get('pid'))

    def index_at(self,position,default=-1):
        if not self.bar:return default
        index=self.bar.hit(position,default)
        return index if index<len(self.items) else default

    def layout(self):
        if not self.hwnd or not self.win.u.IsWindow(self.hwnd):return
        bar=None
        if (self.target and self.win.u.IsWindow(self.target) and not self.win.u.IsIconic(self.target)
                and self.win.u.IsWindowVisible(self.target) and self.items):
            rect=W.RECT()
            if not self.win.u.GetClientRect(self.target,C.byref(rect)):return
            scale=(self.win.u.GetDpiForWindow(self.target) or 96)/96
            bar=top_bar(self.items,self.config,rect.right,scale,self.bar_page)
        if not bar:
            self.bar=None
            self.win.u.ShowWindow(self.hwnd,0)
            self.track_hover(False)
            return
        geometry=bar.geometry
        flags=0x10|0x40  # SWP_NOACTIVATE | SWP_SHOWWINDOW
        if self.owned_popup:
            origin=W.POINT(*geometry[:2])
            if not self.win.u.ClientToScreen(self.target,C.byref(origin)):return
            geometry=(origin.x,origin.y,*geometry[2:])
            flags|=0x4  # SWP_NOZORDER
        show=not self.win.u.IsWindowVisible(self.hwnd)
        redraw=show or self.geometry is None or self.bar!=bar or self.scale!=scale
        if self.target!=getattr(self,'bar_theme_host',None):
            self.read_bar_preferences()
            redraw=True
        if geometry!=self.geometry or show:
            if not self.win.u.SetWindowPos(self.hwnd,W.HWND(0),*geometry,flags):
                return
            self.geometry=geometry
            self.layout_events+=1
        self.scale=scale;self.bar=bar;self.bar_page=bar.page
        if redraw:self.request_repaint()

    def read_bar_preferences(self):
        # Use the host's title-bar preference, independent of the desktop wallpaper.
        self.bar_theme_host=self.target
        dark=W.BOOL()
        try:
            read=C.WinDLL('dwmapi').DwmGetWindowAttribute
            self.bar_dark=read(W.HWND(self.target),20,C.byref(dark),C.sizeof(dark))==0 and bool(dark.value)
        except (OSError,AttributeError):
            self.bar_dark=False
        self.bar_motion=animations_enabled(self.win)

    def request_repaint(self,rect=None):
        """Coalesce content changes; ULW surfaces do not rely on WM_PAINT.

        Parent backdrop changes are handled by the compositor without waking us.
        """
        if not self.hwnd or time.monotonic()<getattr(self,'alpha_retry_due',0):return
        box=None if rect is None else (rect.left,rect.top,rect.right,rect.bottom)
        if getattr(self,'alpha_paint_pending',False):
            old=self.alpha_dirty
            self.alpha_dirty=None if box is None or old is None else (min(box[0],old[0]),min(box[1],old[1]),max(box[2],old[2]),max(box[3],old[3]))
            return
        self.alpha_dirty=box;self.alpha_paint_pending=True
        if not self.win.u.PostMessageW(self.controller,0x8007,0,0):
            self.alpha_paint_pending=False;raise C.WinError(C.get_last_error())

    def row_usage(self,item):
        snapshot=self.usage
        if not isinstance(snapshot,dict) or snapshot.get('date') != dt.date.today().isoformat():
            return None
        if self.usage_error:
            # Display-only grace period, measured from the original successful read.
            stamp = snapshot.get('updatedAt')
            if not isinstance(stamp, (int, float)) or not 0 <= time.time() - stamp <= 900:
                return None
        row=snapshot.get('providers',{}).get(item['provider'])
        if isinstance(row,dict):
            # A request with no metering is different from an idle provider.
            return row if known_total(row) else None
        if snapshot.get('partial'):
            return None
        # A complete snapshot with no provider row means zero at sample time.
        return {'totalTokens':0,'requests':0,'reportedRequests':0,
                'inputTokens':0,'outputTokens':0,'cachedInputTokens':0}

    @staticmethod
    def restore_last_usage():
        try:
            state=json.loads(CONFIG.with_name('sidebar-status.json').read_text(encoding='utf-8'))
            usage=state.get('usage')
            usage=usage if isinstance(usage,dict) and isinstance(usage.get('providers'),dict) else None
            return usage,state.get('usageError')
        except (OSError,ValueError,TypeError):return None,None

    def refresh(self):
        # A complete boundary sample already reads quota; do not launch a
        # second app-server process while that transaction is in flight.
        if getattr(self,'boundary_busy',False):
            self.next_refresh=time.time()+5;return
        return super().refresh()

    def refresh_usage(self):
        if self.usage_busy or getattr(self,'boundary_busy',False):
            if getattr(self,'boundary_busy',False):self.next_usage=time.time()+5
            return
        self.next_usage=time.time()+self.config['refreshSeconds']
        if self.test_host:
            return
        self.usage_busy=True
        def worker():
            try:
                self.usage_results.put((fetch_usage(),None))
            except Exception as exc:
                self.usage_results.put((None,type(exc).__name__))
            self.win.u.PostMessageW(self.controller,0x8003,0,0)
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception:
            self.usage_busy=False;self.next_usage=time.time()+5
            self.usage_error='后台读取暂不可用'


    def refresh_month(self):
        if self.month_busy or self.test_host:return
        self.month_busy=True;self.next_month=time.time()+300
        def worker():
            results=[]
            for period in ('30d','7d'):
                try:results.extend((fetch_usage(period),None))
                except Exception as exc:results.extend((None,type(exc).__name__))
            self.month_results.put(tuple(results))
            self.win.u.PostMessageW(self.controller,0x8004,0,0)
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception:
            self.month_busy=False;self.next_month=time.time()+5
            self.month_error=self.week_error='后台读取暂不可用'


    def paint(self,hwnd,dc):
        # Keep WM_PRINTCLIENT diagnostics on the exact same pixels as the live bar.
        from sidebar_transparency import print_client
        print_client(self,dc)

    def item_art(self,item,scale):
        """Cache static glyphs separately from the animation. No I/O in paint."""
        from sidebar_styles import token_art,module_image
        kind=item['type']
        if kind=='weekly_quota':
            from quota_styles import quota_image
            data=self.data if self.valid() else {}
            five=data.get('fiveHour')
            short=five.get('remaining') if isinstance(five,dict) and five.get('resetsAt',0)>time.time() else None
            reset=self.reset_signals.view()
            signal='confirmed' if reset.get('accountConfirmation') else 'amber' if reset.get('state')=='signal' else None
            art=quota_image(scale,self.config.get('quotaStyle','01'),data.get('remaining'),short,self.bar_dark,signal)
            return art,None,None,False
        if kind!='opencodex_today':
            from sidebar_modules import module_value
            value=module_value(kind,self.modules.view(),self.config)
            return module_image(scale,kind,str(value),self.bar_dark),None,None,False
        usage=self.row_usage(item)
        value=compact_tokens(usage['totalTokens'] if usage else None)
        provider=item['provider']
        label='GPT' if provider=='openai' else item['label']
        art,mark_x=token_art(scale,label,value,self.config['style'],self.bar_dark)
        if not self.config.get('activityEnabled',True):
            return art,None,None,False
        cached=getattr(self,'cached_indicator_map',{}).get(provider)
        (running,completed),health=cached or (self.indicators(provider),self.chain_health(provider))
        return art,mark_x,('running' if running else health[0]),completed

    def mark_strength(self,now):
        return round(breathing_level(now)*32)/32 if self.bar_motion else .85


    def indicators(self,provider):
        if not self.config.get('activityEnabled',True):return False,False
        from sidebar_modules import provider_indicators
        # The persisted thread snapshot can lag behind the live Codex turn:
        # some sessions keep an old rollout mtime while their turn is still
        # inProgress.  The authenticated local activity endpoint is the
        # authoritative short lived signal for an actually active request.
        activity=self.activity.details(provider)
        snapshot=self.modules.view()
        # OpenCodex 2.86 removed provider-activity.  When its replacement is
        # unavailable and the background module snapshot is stale, refresh the
        # existing read-only Codex session cache directly. This preserves the
        # real inProgress signal for the current Codex window without treating
        # completed usage logs as an active request.
        # Native subagents are read by the Modules background worker. Keep
        # task lists parent-only, but merge the already-cached running workers
        # for provider indicators. The paint path must never scan SQLite or
        # rollout files.
        running_subagents={'tasks_running':(snapshot.get('subagentTasks') or {}).get('tasks_running',[])}
        merged=dict(snapshot)
        tasks={k:list(v) for k,v in (snapshot.get('tasks') or {}).items()}
        existing={t.get('id') for t in tasks.get('tasks_running',[])}
        tasks['tasks_running']=tasks.get('tasks_running',[])+[t for t in running_subagents['tasks_running'] if t.get('id') not in existing]
        merged['tasks']=tasks; snapshot=merged
        if snapshot.get('taskError') or time.time()-snapshot.get('updatedAt',0)>20:
            # Keep the UI path read-only when the background snapshot is stale;
            # the next Modules refresh will replace it without blocking paint.
            pass
        return provider_indicators(provider,snapshot,
                                   live_requests=activity.get('requests',()),
                                   active=self.activity.active(provider))

    def gpt_running_count(self):
        snapshot=self.modules.view();requests=self.activity.details('openai').get('requests',())
        ids={r.get('conversationId') for r in requests if r.get('provider')=='openai' and r.get('conversationId')}
        tasks=snapshot.get('tasks',{}).get('tasks_running',[]) if not snapshot.get('taskError') else []
        count=0
        for task in tasks:
            model=task.get('model') or '';route=model.split('/',1)[0] if '/' in model else task.get('provider')
            if route=='openai' or task.get('id') in ids or task.get('innerId') in ids:count+=1
        return max(count,self.activity.count('openai') or 0)

    def chain_health(self,provider):
        # Optional request telemetry must not turn missing extension support into a link failure.
        if any(r.get('retries',0)>0 for r in self.activity.details(provider)['requests']):return ('amber','本次请求发生重试')
        return self.telemetry.view(provider)['health']

    def live_speed_metrics(self,provider,state):
        if state not in ('waiting','output','running'):return None,None
        from live_metrics import request_metrics
        metrics=request_metrics(self.activity.details(provider))
        return (metrics['first'],metrics['output']) if metrics else (None,None)

    def refresh_visible_metrics(self,now):
        """Repaint a visible Token card even when the pointer never moves."""
        if not getattr(self,'tooltip_active',False) or not getattr(self,'hover_item',None):return
        kind=self.selected_item()['type']
        if kind!='opencodex_today':return
        if not getattr(self,'foreground_mode',True) or not getattr(self,'config',{}).get('realtimeMetricsEnabled',True):return
        if now<getattr(self,'next_metrics_paint',0):return
        self.next_metrics_paint=now+.25
        self.update_tooltip()

    def set_hover_tile(self,item):
        if item==getattr(self,'hover_tile',None):return
        self.hover_tile=item
        # Only pointer entry/exit changes the backdrop; never animate/reposition
        # the child or add another timer for this small hover affordance.
        self.request_repaint()

    def background_hover_hit(self):
        if not getattr(self,'hwnd',None) or not self.target:return False
        if not self.win.u.IsWindowVisible(self.hwnd) or self.win.u.IsIconic(self.target):return False
        cursor=W.POINT()
        if not self.win.u.GetCursorPos(C.byref(cursor)):return False
        hit=self.win.u.WindowFromPoint(cursor)
        return hit==self.hwnd or bool(getattr(self,'tooltip_active',False) and hit==self.tooltip)

    def poll_hover(self):
        composer=getattr(self,'composer_usage',None)
        if composer and not self.test_host and self.composer_usage_enabled() and self.composer_foreground():
            if composer.anchor_due(time.monotonic()):self.refresh_composer()
            if composer.rect:composer.poll_pointer()
        if not getattr(self,'interaction_mode',True) and not self.background_hover_hit():
            self.win.u.KillTimer(self.controller,2);self.hover_timer_ms=None
            self.set_hover_tile(None);self.track_hover(False);return
        # Do not reorder the child window on every 75 ms animation frame.
        # Chromium can repaint adjacent native UI when its sibling z-order is
        # repeatedly touched; the low-frequency heartbeat and WinEvent path
        # still repair stacking when the host actually changes it.
        now=time.monotonic()
        if now>=getattr(self,'next_indicator_check',0):
            states=[]
            if self.config.get('activityEnabled',True):
                for item in self.items:
                    if item['type']=='opencodex_today':
                        states.append((item['provider'],self.indicators(item['provider']),self.chain_health(item['provider'])))
            self.cached_indicator_states=tuple(states)
            self.cached_indicator_map={provider:(indicators,health) for provider,indicators,health in self.cached_indicator_states}
            self.next_indicator_check=now+.5
        states=self.cached_indicator_states
        active=self.bar_motion and any(indicators[0] for _,indicators,health in states)
        self.set_hover_cadence(75 if active else 150)
        changed=states!=getattr(self,'last_activity_states',None)
        self.last_activity_states=states
        strength=self.mark_strength(now) if active else None
        pulse_changed=strength!=getattr(self,'last_mark_strength',None)
        self.last_mark_strength=strength
        if (pulse_changed or changed) and self.hwnd and self.win.u.IsWindowVisible(self.hwnd) and not self.win.u.IsIconic(self.target):
            if changed:self.request_repaint()
            else:
                items=self.items
                for index,left,right in self.bar.cells if self.bar else ():
                    if not 0<=index<len(items):continue
                    item=items[index]
                    if item['type']=='opencodex_today' and self.cached_indicator_map.get(item['provider'],((False,False),(None,None)))[0][0]:
                        unit=self.scale*self.bar.zoom
                        y=self.bar.geometry[3]/2
                        r=W.RECT(left,round(y-5*unit)-1,right,round(y+5*unit)+1)
                        self.request_repaint(r)
        # Resolve the actual icon under the pointer before handling its popup.
        # Moving onto the popup must remove the icon's hover wash immediately.
        item=None
        if self.hwnd and self.win.u.IsWindow(self.hwnd):
            point,bounds=W.POINT(),W.RECT()
            if self.win.u.GetCursorPos(C.byref(point)) and self.win.u.GetWindowRect(self.hwnd,C.byref(bounds)):
                index=self.index_at(point.x-bounds.left)
                if bounds.left<=point.x<bounds.right and bounds.top<=point.y<bounds.bottom and index>=0:item=self.items[index]['id']
        self.set_hover_tile(item)
        if getattr(self,'menu_active',False):return
        self.refresh_visible_metrics(now)
        leaving=getattr(self,'tooltip_motion',None)
        if leaving and not leaving[2] and item is not None and item==leaving[5]:
            self.hover_item=item;self.hover_departed=None
            self.open_tooltip()
        if self.tooltip_active and self.tooltip:
            cursor,tip=W.POINT(),W.RECT()
            self.win.u.GetCursorPos(C.byref(cursor));self.win.u.GetWindowRect(self.tooltip,C.byref(tip))
            if self.win.u.IsIconic(self.target):
                self.track_hover(False);return
            if tip.left<=cursor.x<tip.right and tip.top<=cursor.y<tip.bottom:
                self.hover_departed=None
                index=self.hover_hit((cursor.x-tip.left)/self.scale,(cursor.y-tip.top)/self.scale)
                if index!=getattr(self,'hover_focus',None):
                    self.hover_focus=index;self.last_tooltip_text=None;self.update_tooltip()
                return
        if self.hwnd and self.win.u.IsWindow(self.hwnd):
            if item is None and self.tooltip_active:
                if getattr(self,'hover_departed',None) is None:self.hover_departed=time.monotonic()
                if time.monotonic()-self.hover_departed<.4:return
            else:self.hover_departed=None
            if item!=self.hover_item:
                self.hover_focus=None;self.hover_offset=0
                self.track_hover(False)
                self.hover_item=item
                self.last_tooltip_text=None
        if self.hover_item is None:
            self.track_hover(False)
            return
        super().poll_hover()

    def hover_hit(self,x,y):
        return next((i for i,(rect,action) in enumerate(getattr(self,'hover_actions',[])) if rect[0]<=x<rect[2] and rect[1]<=y<rect[3]),None)

    def hover_action(self,index):
        action=self.hover_actions[index][1]
        try:
            from sidebar_details import open_thread,open_shortcut
            if action[0]=='thread':open_thread(action[1])
            elif action[0]=='shortcut':open_shortcut(action[1])
            elif action[0]=='url':
                from sidebar_modules import local_url
                import os
                local_url(action[1]);os.startfile(action[1])
            self.track_hover(False)
        except Exception:
            self.log_error()

    def selected_item(self):
        return next((i for i in self.items if i['id']==self.hover_item),self.items[-1])

    def show_item_card(self):
        """Show the hovered module card without opening Status Center."""
        if not self.items or not self.hwnd or not self.tooltip:return
        point=W.POINT();bounds=W.RECT()
        if not (self.win.u.GetCursorPos(C.byref(point)) and self.win.u.GetWindowRect(self.hwnd,C.byref(bounds))):return
        index=self.index_at(point.x-bounds.left)
        if index==NEXT_PAGE:
            self.flip_page(1)
            return
        if index<0:return
        item=self.items[index]
        if self.hover_item!=item['id']:
            self.track_hover(False)
            self.hover_item=item['id'];self.hover_focus=None;self.hover_offset=0;self.last_tooltip_text=None
        self.open_tooltip();self.hover_since=time.monotonic()

    def flip_page(self,delta):
        if not self.bar or self.bar.pages<=1:return
        self.track_hover(False)
        self.hover_item=self.hover_tile=self.hover_focus=None
        self.bar_page=(self.bar.page+delta)%self.bar.pages
        self.layout()

    def create_tooltip(self):
        self.stop_tooltip_motion()
        super().create_tooltip()

    def track_hover(self,inside,now=None):
        if inside:
            super().track_hover(True,now)
            return
        self.hover_since=None
        if not self.tooltip_active:return
        if (not self.tooltip or not getattr(self,'controller',None) or self.closing
                or not self.target or self.win.u.IsIconic(self.target) or not animations_enabled(self.win)):
            self.hide_tooltip()
            return
        self.tooltip_active=False
        tip=W.RECT()
        if not self.win.u.GetWindowRect(self.tooltip,C.byref(tip)):
            self.hide_tooltip()
            return
        self.start_tooltip_motion(getattr(self,'tooltip_alpha',1.),0.,(tip.left,tip.top))

    def open_tooltip(self):
        if self.tooltip_active:
            self.update_tooltip(force=True)
            return
        previous=getattr(self,'tooltip_motion',None)
        resume=previous and not previous[2] and previous[5]==self.hover_item
        initial=self.tooltip_alpha if resume else 0.
        position=previous[3] if resume else None
        if previous:
            if not resume:self.hide_tooltip()
            else:self.stop_tooltip_motion()
        if not getattr(self,'controller',None) or not animations_enabled(self.win):
            super().open_tooltip()
            self.tooltip_alpha=1.
            return
        # Render a new card while hidden; on reversal reuse the already
        # presented image so a full-opacity frame never interrupts the fade.
        if not resume:self.update_tooltip(force=True)
        self.tooltip_active=True
        self.start_tooltip_motion(initial,1.,position)
        self.win.u.ShowWindow(self.tooltip,4)

    def start_tooltip_motion(self,initial,target,position):
        self.stop_tooltip_motion()
        try:
            surface=LayeredSurface(self.win,self.tooltip_surface)
            self.tooltip_motion=(time.monotonic(),initial,target,position,surface,self.hover_item)
            self.paint_tooltip_motion(progress=0)
            if self.tooltip_motion and not self.win.u.SetTimer(self.controller,TOOLTIP_MOTION_TIMER,15,None):
                self.paint_tooltip_motion(progress=1)
        except Exception:
            self.stop_tooltip_motion()
            if not target:self.hide_tooltip()
            else:
                upload(self.win,self.tooltip,self.tooltip_surface)
                self.tooltip_alpha=1.
                self.position_tooltip()

    def stop_tooltip_motion(self):
        motion=getattr(self,'tooltip_motion',None)
        if not motion:return
        self.tooltip_motion=None
        self.win.u.KillTimer(self.controller,TOOLTIP_MOTION_TIMER)
        motion[4].close()

    def hide_tooltip(self):
        self.stop_tooltip_motion()
        if self.tooltip:self.win.u.ShowWindow(self.tooltip,0)
        self.tooltip_active=False
        self.tooltip_alpha=0.

    def paint_tooltip_motion(self,progress=None):
        motion=getattr(self,'tooltip_motion',None)
        if not motion:return
        start,initial,target,position,surface,_=motion
        duration=FADE_TIME*abs(target-initial)
        if progress is None:progress=min(1.,(time.monotonic()-start)/duration) if duration else 1.
        if not target and (progress>=1 or not initial):
            self.hide_tooltip()
            return
        amount=ease(progress)
        alpha=initial+(target-initial)*amount
        if target:
            x,y=self.tooltip_anchor((surface.size.cx,surface.size.cy))
            left,top=position or (x,y-round(POPUP_TRAVEL*self.scale))
            position=(round(left+(x-left)*amount),round(top+(y-top)*amount))
        surface.present(self.tooltip,round(255*alpha),position)
        self.tooltip_alpha=alpha
        if progress>=1:self.stop_tooltip_motion()

    def present_tooltip(self):
        motion=getattr(self,'tooltip_motion',None)
        if motion:
            if not motion[2]:return  # Keep the last visible image intact while leaving.
            surface=LayeredSurface(self.win,self.tooltip_surface)
            self.tooltip_motion=(*motion[:4],surface,motion[5])
            motion[4].close()
            self.paint_tooltip_motion()
        else:
            upload(self.win,self.tooltip,self.tooltip_surface)
            self.tooltip_alpha=1.
            if self.tooltip_active:self.position_tooltip()

    def update_tooltip(self,force=False):
        if not force and not self.tooltip_active:return
        if not self.tooltip or not self.items:
            return
        item=self.selected_item()
        if item['type']=='weekly_quota':
            self.hover_actions=[]
            from hover_panel import render_quota_chart
            cycle=self.quota_history.view() or {};cache_cycle={k:v for k,v in cycle.items() if k not in ('lastAt','lastRemaining')};valid=self.valid();focus=getattr(self,'hover_focus',None)
            remaining=self.data['remaining'] if valid else None;reset=self.data.get('resetsAt') if valid else cycle.get('reset')
            five_hour=self.data.get('fiveHour') if valid else None
            plan_type=self.data.get('planType') if valid else None
            if not (isinstance(five_hour,dict) and five_hour.get('resetsAt',0)>time.time()):five_hour=None
            reset_signal=self.reset_signals.view()
            role=self.data.get('quotaAccount') if valid else self.config.get('quotaAccount')
            reset_signal={**reset_signal,'quotaAccountLabel':{'main':'登录账号','secondary':'号池账号'}.get(role)}
            age=reset_signal.get('syncAgeSeconds')
            if isinstance(age,(int,float)):
                reset_signal={**reset_signal,'syncAgeSeconds':min(3600,max(0,int(age//60)*60))}
            countdown_tick=int(time.time()/60) if isinstance((reset_signal.get('explicitSignal') or {}).get('targetAt'),(int,float)) else 0
            key=(item['id'],remaining,reset,str(five_hour),plan_type,str(cache_cycle),str(reset_signal),countdown_tick,focus,self.scale,dt.date.today())
            if key!=self.last_tooltip_text:
                self.tooltip_surface,self.quota_actions=render_quota_chart(self.scale,remaining,reset,cycle,focus,dt.date.today().isoformat(),five_hour,plan_type,reset_signal,sample_at=self.data.get('updatedAt') if valid else None)
                self.present_tooltip();self.last_tooltip_text=key
            self.hover_actions=getattr(self,'quota_actions',[])
            return
        if item['type']!='opencodex_today':
            from hover_panel import render_panel
            rows=[];snapshot=self.modules.view();kind=item['type']
            if kind.startswith('tasks_'):
                from hover_panel import topic_row
                rows=[topic_row(r,'completed' if kind=='tasks_done' else 'running') if kind!='tasks_pending' else (r['title'],'等待确认',('thread',r['id'])) for r in snapshot.get('tasks',{}).get(kind,[])]
                if not rows:rows=[('状态暂不可确认' if kind=='tasks_pending' else '暂无会话',snapshot.get('taskError') or '',None)]
            elif kind=='services':
                rows=[(r['label'],r['detail'],('url',r['url'])) for r in snapshot.get('services',[])]
            elif kind=='shortcuts':
                rows=[(r['label'],'打开',('shortcut',r)) for r in self.config.get('shortcuts',[])]
            else:
                cycle=self.quota_history.view() or {}
                rows=[('剩余周额度',f"{self.data['remaining']:g}%" if self.valid() else '—',None)]
                if self.valid():rows.append(('下次重置',dt.datetime.fromtimestamp(self.data['resetsAt']).strftime('%m/%d %H:%M'),None))
                rows.extend((day[5:].replace('-','/'),f"已观测 {r['points']:g} 个百分点",None) for day,r in sorted(cycle.get('days',{}).items()))
            offset=min(getattr(self,'hover_offset',0),max(0,len(rows)-6));self.hover_offset=offset
            shown=rows[offset:offset+6]
            key=(item['id'],str(rows),offset,getattr(self,'hover_focus',None),self.scale)
            if key!=self.last_tooltip_text:
                self.tooltip_surface,self.hover_actions=render_panel(self.scale,item['label'],shown,getattr(self,'hover_focus',None),f'{offset+1}–{min(offset+6,len(rows))} / {len(rows)} · 滚轮翻阅' if len(rows)>6 else '')
                self.present_tooltip();self.last_tooltip_text=key
            return
        self.hover_actions=[]
        row=self.row_usage(item)
        month=item_usage(self.month_usage,item['provider'],max_age=900) if not self.month_error else None
        week=item_usage(self.week_usage,item['provider'],max_age=900) if not self.week_error else None
        notes=self.usage_notes(item)
        activity_status=None
        running,completed=self.indicators(item['provider'])
        telemetry=self.telemetry.view(item['provider'])
        realtime=self.config.get('realtimeMetricsEnabled',True)
        if realtime and self.config.get('activityEnabled',True):
            state=self.activity.state(item['provider'])
            if running:activity_status=state if state in ('waiting','output') else 'running'
            health=self.chain_health(item['provider'])
            # The recent-request line already names a failed or incomplete
            # outcome. Keep only health notes that add specific information
            # such as retry, authentication, rate limit, or a failure streak.
            if health[0] and health[1] not in ('最近请求失败','最近请求未完成'):
                notes.append(health[1])
        from live_metrics import request_metrics,running_sample
        # Take one snapshot for both the chosen request's state and its metrics.
        activity_details=self.activity.details(item['provider']) if realtime and self.config.get('activityEnabled',True) else {}
        live=request_metrics(activity_details) if realtime else None
        live_first=live_output=None
        previous=telemetry.get('previous')
        recent_row=telemetry['latest']
        samples=telemetry.get('samples',telemetry.get('recent',[]))
        from sidebar_telemetry import previous_speed_description
        previous_output=False
        if live or activity_status:
            before=None
            if live:
                activity_status=live['state'];live_first=live['first'];live_output=live['output']
                before=live['request']['startedAt']
            else:
                sample=running_sample(item['provider'],telemetry,self.modules.view())
                if sample:
                    recent_row=sample
                    first=sample.get('firstOutputMs')
                    live_first=f'{first/1000:.1f}s' if first is not None else '未提供'
            history=[r for r in reversed(samples) if r.get('outcome')=='completed'
                     and r.get('decodeTokPerSecond',0)>0
                     and (before is None or r['timestamp']+r['durationMs']<=before and r['timestamp']<before)]
            previous=next(iter(history),None)
            if not live_output or not live_output.endswith(' tok/s'):
                live_output=previous_speed_description(previous)
                previous_output=previous is not None
                previous=history[1] if len(history)>1 else None
        elif recent_row and not recent_row.get('decodeTokPerSecond') and previous:
            live_output=previous_speed_description(previous)
            previous_output=True
            previous=next((r for r in reversed(samples) if r['timestamp']<previous['timestamp']
                           and r.get('outcome')=='completed' and r.get('decodeTokPerSecond',0)>0),None)
        key=(item['id'],str(row),str(week),str(month),str(telemetry),str(previous),tuple(notes),activity_status,live_first,live_output,previous_output,running,completed,self.scale,getattr(self,'hover_focus',None),str(self.modules.view().get('tasks',{})))
        if telemetry['trend']:
            width=getattr(self,'chart_width',240)
            top=(130 if row else 90)+8;step=(width-36)/7
            self.hover_actions=[((18+i*step,top,18+(i+1)*step,top+73),('day',i)) for i in range(7)]
        self.hover_actions.extend(getattr(self,'token_links',[]) if getattr(self,'token_link_item',None)==item['id'] else [])
        if key!=self.last_tooltip_text:
            from sidebar_telemetry import recent_description,speed_description,previous_speed_description
            self.tooltip_surface=render_usage_card(self.scale,item['label'],row,month,notes,week=week,trend=telemetry['trend'],recent=recent_description(recent_row),speed=speed_description(recent_row),previous_speed=previous_speed_description(previous),activity_status=activity_status,live_first=live_first,live_output=live_output,previous_output=previous_output,hover_day=getattr(self,'hover_focus',None))
            if telemetry['trend']:
                width=self.tooltip_surface.width/self.scale;self.chart_width=width;step=(width-36)/7
                self.hover_actions=[((18+i*step,top,18+(i+1)*step,top+73),('day',i)) for i in range(7)]
            self.token_links=[];self.token_link_item=item['id']
            from sidebar_modules import provider_indicators
            from hover_panel import topic_row
            snapshot=self.modules.view();links=[]
            for kind in ('tasks_done','tasks_running'):
                for task in snapshot.get('tasks',{}).get(kind,[]):
                    sample={**snapshot,'tasks':{kind:[task]}}
                    if any(provider_indicators(item['provider'],sample)):
                        links.append(topic_row(task,'completed' if kind=='tasks_done' else 'running'))
            if links:
                from hover_panel import render_panel,TOPIC_PANEL_WIDTH
                from PIL import Image
                focus=getattr(self,'hover_focus',None);base=7 if telemetry['trend'] else 0
                panel,actions=render_panel(self.scale,'',links[:3],focus-base if focus is not None and focus>=base else None,width=TOPIC_PANEL_WIDTH)
                top_y=self.tooltip_surface.height
                panel_y=max(0,top_y-round(4*self.scale))
                combined=Image.new('RGBA',(max(panel.width,self.tooltip_surface.width),panel_y+panel.height))
                combined.alpha_composite(self.tooltip_surface);combined.alpha_composite(panel,(0,panel_y))
                self.tooltip_surface=combined
                self.token_links=[((r[0],r[1]+panel_y/self.scale,r[2],r[3]+panel_y/self.scale),action) for r,action in actions]
                self.hover_actions=[a for a in self.hover_actions if a[1][0]=='day']+self.token_links
            self.present_tooltip()
            self.last_tooltip_text=key

    def tooltip_anchor(self,size):
        # Anchor directly below the selected cell in screen coordinates.
        badge,host=W.RECT(),W.RECT()
        self.win.u.GetWindowRect(self.hwnd,C.byref(badge))
        self.win.u.GetWindowRect(self.target,C.byref(host))
        index=self.items.index(self.selected_item()) if self.items else -1
        cells=self.bar.cells if self.bar else ()
        center=badge.left+next(((lo+hi)//2 for i,lo,hi in cells if i==index),0)
        width=size[0];gap=round(6*self.scale)
        x=max(host.left+gap,min(center-width//2,host.right-width-gap))
        y=badge.bottom+gap
        return x,y

    def usage_notes(self,item):
        snapshot=getattr(self,'usage',None) or {}
        if snapshot.get('date') != dt.date.today().isoformat():
            return []
        notes=[]
        row=snapshot.get('providers',{}).get(item['provider']) or {}
        if row.get('requests') and not known_total(row):
            notes.append('今日有请求，暂未上报 Token')
        elif snapshot.get('partial') or (row.get('reportedRequests') is not None
                                         and row['reportedRequests']<(row.get('requests') or 0)):
            notes.append('今日仅显示已上报的部分用量')
        if getattr(self,'usage_error',None) and self.row_usage(item) is not None:
            notes.append('刷新失败，暂用上次读数')
        return notes

    def position_tooltip(self):
        tip=W.RECT();self.win.u.GetWindowRect(self.tooltip,C.byref(tip))
        x,y=self.tooltip_anchor((tip.right-tip.left,tip.bottom-tip.top))
        if (tip.left,tip.top)!=(x,y):
            self.win.u.SetWindowPos(self.tooltip,W.HWND(-1),x,y,0,0,0x1|0x10)

    def restore_last_quota(self):
        # Previously persisted quota may belong to a different account. Wait for
        # a fresh, explicitly selected observation before showing any balance.
        return None,False

    def read_quota(self,account):
        from pathlib import Path
        from quota_attribution import prepare,estimate
        quota=super().read_quota(account)
        try:
            cycle=prepare(quota,Path(os.environ.get('OPENCODEX_HOME') or Path.home()/'.opencodex'),CONFIG.parent)
        except Exception as exc:
            # Balance remains available even if local evidence is unavailable.
            # Never fall back to the old equal split or borrow another account.
            cycle=estimate(quota,account,{account:[]},{'requests':[],'complete':False})
            cycle['evidenceError']=type(exc).__name__
        quota['_attribution']=cycle
        return quota

    def accept_quota(self,data):
        key=data.get('quotaAccountKey')
        mode=self.config.get('quotaAccount')
        if mode in ('auto','secondary'):
            # A selection can change while the worker reads usage/history.
            # Recheck before a late result can be shown or written to a ledger.
            from quota_attribution import account_key
            self.check_pool_selection(force=True)
            ident=getattr(self,'pool_member',None)
            role='main' if ident=='__main__' else 'secondary'
            if not ident or data.get('quotaAccount')!=role or key!=account_key(role,ident):
                self.next_refresh=0
                return False
        elif mode and (data.get('quotaAccount')!=mode or not key):
            return False
        if 'quotaIdentity' in data:
            if mode=='main':
                self.check_pool_selection(force=True)
            if data['quotaIdentity']!=getattr(self,'pool_identity',None):
                self.next_refresh=0
                return False
        if hasattr(self.quota_history,'select'):
            self.quota_history.select(key)
        if '_attribution' in data:
            self.quota_history.observe(data)
            data={k:v for k,v in data.items() if k!='_attribution'}
        previous=getattr(self,'data',None) or {}
        if previous.get('fiveHour')!=data.get('fiveHour'):
            self.last_visual=None
        if previous.get('quotaAccountKey')!=key:
            self.last_quota_remaining=None;self.pending_settlement=None
        if self.reset_signals.data is not None and self.reset_signals.data.get('quotaAccountKey')!=key:
            self.reset_signals.data.pop('accountConfirmation',None)
            self.reset_signals.data.pop('accountCandidate',None)
            self.reset_signals.data['quotaAccountKey']=key
        super().accept_quota(data)
        return True

    def clear_quota_selection(self):
        self.quota_generation += 1
        self.data=None;self.error=False;self.refresh_failures=0;self.next_refresh=0
        self.last_quota_error=None;self.last_quota_failure_at=None
        self.next_snapshot=0
        self.last_quota_remaining=None;self.pending_settlement=None;self.last_complete_sample=0
        self.quota_history.select(None)
        if isinstance(self.reset_signals.data,dict):
            self.reset_signals.data.pop('accountConfirmation',None)
            self.reset_signals.data.pop('accountCandidate',None)
        self.last_tooltip_text=None

    def check_pool_selection(self,force=False):
        mode=self.config.get('quotaAccount')
        if mode not in ('auto','main','secondary'):
            return
        now=time.monotonic()
        if not force and now < getattr(self,'next_pool_check',0):
            return
        # Reuse the existing heartbeat. Only parse a changed file.
        self.next_pool_check=now+.8
        from pathlib import Path
        from quota_badge import quota_selection
        root=Path(os.environ.get('OPENCODEX_HOME') or Path.home()/'.opencodex')
        member,identity=quota_selection(root,mode)
        if (member,identity)!=(getattr(self,'pool_member',None),getattr(self,'pool_identity',None)):
            self.pool_member,self.pool_identity=member,identity
            self.clear_quota_selection()
            return True
        return False

    def reload_config(self):
        stamp=CONFIG.stat().st_mtime_ns
        if stamp==self.config_stamp:return
        try:
            candidate=load_config()
        except Exception as exc:
            self.config_error=str(exc);return
        self.track_hover(False)
        account_changed=candidate.get('quotaAccount','main')!=self.config.get('quotaAccount','main')
        self.config=candidate;self.config_stamp=stamp;self.config_error=None
        if account_changed:
            self.pool_identity=None;self.pool_member=None;self.next_pool_check=0
            self.clear_quota_selection()
        self.hover_tile=None;self.bar_page=0
        self.activity.set_enabled(self.config.get('realtimeMetricsEnabled',True))
        self.hover_item=None;self.last_tooltip_text=None;self.geometry=None
        self.layout();self.request_repaint()
        self.next_usage=0

    def context_menu(self,hwnd,lparam):
        if not self.items:return
        menu = getattr(self, 'context_process', None)
        if menu is not None and menu.poll() is None:
            return
        self.track_hover(False)
        import subprocess,sys
        from pathlib import Path
        point=W.POINT();self.win.u.GetCursorPos(C.byref(point))
        bounds=W.RECT();self.win.u.GetWindowRect(self.hwnd,C.byref(bounds))
        index=self.index_at(point.x-bounds.left) if hwnd==self.hwnd else -1
        selected=self.items[index]['id'] if index>=0 else getattr(self,'hover_item',None) or ''
        from interaction_runtime import trace
        trace('menu_launch')
        self.context_process=subprocess.Popen([str(Path(sys.executable).with_name('pythonw.exe')),str(CONFIG.with_name('sidebar_context.py')),str(point.x),str(point.y),selected],creationflags=subprocess.CREATE_NO_WINDOW)

    def window_event(self,hook,event,hwnd,obj,child,thread,stamp):
        super().window_event(hook,event,hwnd,obj,child,thread,stamp)
        if not self.closing and hwnd==self.target and obj==0 and child==0 and event in (0x8002,0x8003):
            self.layout()
        if not getattr(self,'power_ready',False) or self.closing:return
        if event==3:
            # Queue on the UI message loop rather than refresh inside WinEvent.
            self.win.u.PostMessageW(self.controller,0x8006,0,0)
        elif event in (0x8001,0x8002,0x8003,0x800B) and hwnd==self.target and obj==0 and child==0:
            self.schedule_composer_refresh()
        elif event in (0x8001,0x8002,0x8003,0x8004,0x8005,0x8006,0x8007,0x8008,0x8009,0x800B):
            if event==0x8004 and hwnd==self.target and obj==0 and child==0:return
            composer=getattr(self,'composer_usage',None)
            if (composer and self.target and hwnd and not self.test_host and self.composer_usage_enabled()
                    and hwnd not in (self.hwnd,composer.window,composer.popup)
                    and self.win.u.GetAncestor(hwnd,2)==self.target and self.composer_foreground()):
                composer.navigation_hint()
                self.arm_composer_wake(composer)

    def arm_composer_wake(self, composer):
        delay=composer.anchor_wake_delay(time.monotonic())
        if delay is not None and not getattr(self,'composer_wake_armed',False):
            self.composer_wake_armed=bool(self.win.u.SetTimer(self.controller,ANCHOR_WAKE_TIMER,delay,None))

    def schedule_composer_refresh(self):
        if getattr(self,'controller',None) and not self.closing:
            self.win.u.PostMessageW(self.controller,ANCHOR_READY,0,0)

    def composer_foreground(self, foreground=None):
        foreground=self.win.u.GetForegroundWindow() if foreground is None else foreground
        return bool(foreground and self.target and (foreground in (self.target,self.tooltip)
                    or self.win.u.GetAncestor(foreground,2)==self.target))

    def refresh_composer(self):
        composer=getattr(self,'composer_usage',None)
        if not composer:return
        if self.test_host or not self.composer_usage_enabled():
            if composer.host:composer.destroy()
        elif self.target and self.win.u.IsWindowVisible(self.target) and not self.win.u.IsIconic(self.target):
            composer.refresh(self.target, background=not self.composer_foreground())
            self.arm_composer_wake(composer)
        elif composer.host:
            composer.suspend()

    def sync_power_mode(self):
        foreground=self.win.u.GetForegroundWindow()
        composer=getattr(self,'composer_usage',None)
        host_foreground=self.composer_foreground(foreground) if composer else foreground in (self.target,self.tooltip)
        if composer and composer.host and not host_foreground and not self.test_host:
            composer.suspend()
        from ui_presence import is_companion
        active=bool(self.test_host or is_companion(foreground) or (self.target and self.win.u.IsWindow(self.target)
                    and not self.win.u.IsIconic(self.target)
                    and host_foreground))
        interactive=bool(active and (self.test_host or host_foreground))
        pointer_active=self.background_hover_hit()
        if interactive!=getattr(self,'interaction_mode',None):
            self.interaction_mode=interactive
            if interactive:self.set_hover_cadence(150)
            elif not pointer_active:
                self.win.u.KillTimer(self.controller,2);self.hover_timer_ms=None
                self.set_hover_tile(None);self.track_hover(False);self.last_mark_strength=None
        if active==getattr(self,'foreground_mode',None):return active
        self.foreground_mode=active
        self.win.u.SetTimer(self.controller,1,1000 if active else 10000,None)
        if active:
            # Keep the breathing animation smooth without waking the paint
            # path at 20 Hz. Only a small clip around the mark is redrawn.
            self.next_indicator_check=0;self.next_pool_check=0;self.last_tooltip_text=None
            # Refresh live state on return, but retain valid history/usage deadlines.
            if time.monotonic()-getattr(self,'last_resume_poll',0)>=2:
                self.modules.next_poll=0;self.telemetry.next_poll=0
                self.last_resume_poll=time.monotonic()
            self.next_snapshot=0
            self.win.u.PostMessageW(self.controller,0x113,1,0)
        elif not pointer_active:
            self.set_hover_tile(None)
            self.track_hover(False);self.last_mark_strength=None
        return active

    def set_hover_cadence(self,milliseconds):
        if milliseconds!=getattr(self,'hover_timer_ms',None):
            self.win.u.SetTimer(self.controller,2,milliseconds,None)
            self.hover_timer_ms=milliseconds

    def detail_snapshot_interval(self):
        # Keep a ten-second heartbeat for consumers of the sanitized file.
        # Opening Details publishes immediately and a visible window gets 2s.
        self.win.u.FindWindowW.argtypes=[W.LPCWSTR,W.LPCWSTR]
        self.win.u.FindWindowW.restype=W.HWND
        hwnd=self.win.u.FindWindowW('TkTopLevel','顶栏 · 状态中心')
        if hwnd and not self.win.u.IsIconic(hwnd):
            from ui_presence import is_companion
            if is_companion(hwnd):return 2
        return 10

    def monitor_gpt_boundary(self):
        """Refresh account quota only at local GPT activity boundaries.

        Other providers never trigger this path.  The delayed idle edge avoids
        treating short tool/request gaps as separate sessions, while the
        minimum interval bounds local app-server and CLI process churn.
        """
        if self.test_host:return
        count=self.gpt_running_count();running=count>0
        now=time.monotonic()
        if self.gpt_active_state is None:
            self.gpt_active_state=running;self.gpt_active_count=count;self.gpt_active_since=now if running else 0;return
        if running!=self.gpt_active_state:
            self.gpt_active_state=running
            self.gpt_active_count=count
            self.gpt_active_since=now if running else 0
            self.gpt_boundary_due=now if running else now+8
            self.gpt_boundary_active=True
        elif running and self.gpt_active_since and now-self.gpt_active_since>=600 and now-self.last_gpt_boundary_refresh>=600:
            self.gpt_boundary_due=now;self.gpt_boundary_active=True
        elif running:self.gpt_active_count=count
        pending=self.pending_settlement
        if pending and not running and now>=pending['due']:
            self.pending_settlement=None;self.refresh_complete_sample(True,settlement=True)
        if self.gpt_boundary_due and now>=self.gpt_boundary_due and now-self.last_gpt_boundary_refresh>=20:
            self.gpt_boundary_due=0;self.last_gpt_boundary_refresh=now
            active=self.gpt_boundary_active;self.gpt_boundary_active=False
            self.refresh_complete_sample(active)

    def refresh_complete_sample(self,local_active,settlement=False):
        """Fetch quota and local GPT usage as one committed sample."""
        if self.boundary_busy or self.busy or self.usage_busy:
            self.gpt_boundary_due=time.monotonic()+2;self.gpt_boundary_active=self.gpt_boundary_active or bool(local_active);return
        if time.monotonic()-self.last_complete_sample<10:return
        self.boundary_busy=True
        account=self.config.get('quotaAccount','main');generation=getattr(self,'quota_generation',0)
        def worker():
            try:
                from quota_badge import fetch_quota
                quota=self.read_quota(account);usage=fetch_usage();error=None
            except Exception as exc:quota=usage=None;error=type(exc).__name__
            self.boundary_results.put((quota,usage,bool(local_active),bool(settlement),error,generation))
            self.win.u.PostMessageW(self.controller,0x8009,0,0)
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception:self.boundary_busy=False

    def refresh_reset_signals(self):
        # The existing heartbeat also consumes a result if its wake-up was lost.
        self.apply_reset_signal_result()
        if not self.reset_signals.begin_refresh():return
        def worker():
            try:data=self.reset_signals.fetcher();error=None
            except Exception as exc:data=None;error=type(exc).__name__
            self.reset_signal_results.put((data,error))
            try:self.win.u.PostMessageW(self.controller,0x800A,0,0)
            except Exception:pass  # The heartbeat will consume the queued result.
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception as exc:self.reset_signals.finish_refresh(error=type(exc).__name__)

    def apply_reset_signal_result(self):
        try:data,error=self.reset_signal_results.get_nowait()
        except queue.Empty:return
        if self.reset_signals.finish_refresh(data,error):
            try:
                self.last_tooltip_text=None;self.request_repaint();self.update_tooltip();self.publish_details()
            except Exception:self.log_error()

    def check_for_update(self):
        if not hasattr(self,'update_results') or not hasattr(self,'win'):return
        if self.test_host or getattr(self,'update_busy',False) or time.time()<getattr(self,'next_update_check',0):return
        try:
            from update_client import load_config
            update_config=load_config()
            self.update_check_seconds=update_config['checkSeconds'] if update_config else 21600
        except Exception:
            self.update_check_seconds=21600
        self.next_update_check=time.time()+self.update_check_seconds;self.update_busy=True
        def worker():
            try:
                from update_client import check
                self.update_results.put(check())
            except Exception as exc:self.update_results.put({'state':'error','error':type(exc).__name__})
            self.win.u.PostMessageW(self.controller,0x800B,0,0)
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception:self.update_busy=False

    def heartbeat(self):
        # Release checks are independent of the visible animation and should
        # continue at a very low cadence while the host is in background mode.
        # All network work still runs on a worker thread.
        if not self.test_host:self.check_for_update()
        if not self.test_host and getattr(self,'gateway_patch',None):
            self.gateway_patch.tick(self.config.get('realtimeMetricsEnabled',True))
        if not self.sync_power_mode():
            if not self.target or not self.win.u.IsWindow(self.target):self.find_target()
            # OpenCodex normally has focus when the user switches accounts.
            # On the existing slow tick, wake only for a changed selection.
            if (not self.test_host and getattr(self,'hwnd',None) and self.target
                    and self.win.u.IsWindowVisible(self.hwnd) and not self.win.u.IsIconic(self.target)
                    and self.config.get('quotaAccount') in ('auto','main','secondary')):
                if self.check_pool_selection():
                    self.update_visual()
                    self.write_status()
                if getattr(self,'pool_member',None) and self.next_refresh==0 and not self.busy and not self.boundary_busy:
                    self.refresh()
            self.refresh_composer()
            return
        self.ensure_child_front()
        if not self.test_host:self.telemetry.poll()
        if not self.test_host:
            self.modules.poll(self.config)
        if not self.test_host and self.config.get('activityEnabled',True) and self.config.get('realtimeMetricsEnabled',True):self.activity.poll()
        if not self.test_host:self.refresh_reset_signals()
        if self.config.get('activityEnabled',True):self.monitor_gpt_boundary()
        try:self.reload_config()
        except OSError:self.config_error='配置文件暂不可读，保留上次有效配置'
        if not self.test_host:self.check_pool_selection()
        self.refresh_composer()
        if time.time()>=self.next_usage and not self.usage_busy:self.refresh_usage()
        if time.time()>=self.next_month and not self.month_busy:self.refresh_month()
        if not self.test_host and time.time()>=self.next_maintenance:
            self.next_maintenance=time.time()+6*3600
            try:
                from sidebar_maintenance import maintain
                threading.Thread(target=maintain,daemon=True).start()
            except Exception:pass
        if self.compact_rows.update(self.config,self.modules.view()):
            self.track_hover(False);self.hover_item=None;self.last_tooltip_text=None;self.geometry=None
        retry=getattr(self,'alpha_retry_due',0)
        if retry and time.monotonic()>=retry:
            self.alpha_retry_due=0;self.request_repaint()
        super().heartbeat()
        # Legacy mode reuses the existing heartbeat/log worker. No live timer:
        # repaint only when a completed-request log actually changes.
        if not self.config.get('realtimeMetricsEnabled',True):
            signature=getattr(self.telemetry,'signature',None)
            if signature!=getattr(self,'legacy_tooltip_signature',None):
                self.legacy_tooltip_signature=signature
                if self.tooltip_active:self.update_tooltip()
        if self.valid():
            remaining=self.data.get('remaining')
            if self.reset_signals.dismiss_confirmation_after_use(remaining):
                self.last_tooltip_text=None;self.request_repaint()
            if self.last_quota_remaining is not None:
                if self.reset_signals.observe_account(self.last_quota_remaining,remaining,self.data.get('updatedAt')):
                    self.last_tooltip_text=None;self.request_repaint()
            self.last_quota_remaining=remaining
        if not self.test_host and self.valid() and self.quota_alert.due(self.config,self.data):
            import subprocess,sys
            from pathlib import Path
            process=getattr(self,'alert_process',None)
            if process is None or process.poll() is not None:
                self.alert_process=subprocess.Popen([str(Path(sys.executable).with_name('pythonw.exe')),str(CONFIG.with_name('sidebar_options.py')),str(self.data['remaining']),str(self.config['quotaAlertThreshold'])],creationflags=subprocess.CREATE_NO_WINDOW)
                self.quota_alert.mark(self.config,self.data)
        if not self.test_host:
            if self.valid():
                local=item_usage(self.usage,'openai',max_age=max(180,3*self.config['refreshSeconds'])) if not self.usage_error else None
                if local is not None:
                    local={**local,'date':self.usage.get('date'),'updatedAt':self.usage.get('updatedAt')}
                self.quota_history.observe(self.data,local,bool(self.gpt_active_state),False)
            if time.time()>=self.next_snapshot:
                self.publish_details();self.next_snapshot=time.time()+self.detail_snapshot_interval()
        module_visual=str({k:v for k,v in self.modules.view().items() if k!='updatedAt'})
        if module_visual!=getattr(self,'last_module_visual',None):
            self.last_module_visual=module_visual
            if self.hwnd:self.request_repaint()
        visual=tuple((i['id'],compact_tokens((self.row_usage(i) or {}).get('totalTokens'))) for i in self.items if i['type']=='opencodex_today')
        if visual!=getattr(self,'last_usage_visual',None):
            self.last_usage_visual=visual
            if self.hwnd:self.request_repaint()
        signal=self.reset_signals.view();tick=int(time.time()/60) if isinstance((signal.get('explicitSignal') or {}).get('targetAt'),(int,float)) else 0
        if tick!=getattr(self,'last_reset_countdown_tick',None):
            self.last_reset_countdown_tick=tick
            if self.tooltip_active and self.hover_item and self.selected_item()['type']=='weekly_quota':self.update_tooltip()

    def write_status(self):
        super().write_status()
        status={'version':1,'items':self.items,'quotaStyle':self.config.get('quotaStyle'),'usage':self.usage,'usageError':self.usage_error,'configError':self.config_error,
                'refreshSeconds':self.config['refreshSeconds'],'boundaryBusy':self.boundary_busy,'lastCompleteSample':self.last_complete_sample,
                'activitySource':getattr(self.activity,'source',None),'realtimeMetricsEnabled':self.config.get('realtimeMetricsEnabled',True),'pluginVersion':PLUGIN_VERSION}
        composer=getattr(self,'composer_usage',None)
        if composer and self.composer_usage_enabled():
            status['composerUsage']=composer.status()
        elif composer and self.inline_composer_owns_target():
            status['composerUsage']={'mode':'inline'}
        elif composer:
            status['composerUsage']={'mode':'inline', 'connected':False,
                                    'enabled':composer_enabled(self.config)}
        if status!=getattr(self,'last_plugin_status',None):
            path=CONFIG.with_name('test-sidebar-status.json' if self.test_host else 'sidebar-status.json')
            if write_runtime_json(path,status):self.last_plugin_status=status

    def window_proc(self,hwnd,msg,wp,lp):
        if msg in (0x1A,0x31A,0x320) and self.target:
            self.read_bar_preferences()
            self.request_repaint()
        if msg==0x113 and wp==TOOLTIP_MOTION_TIMER and hwnd==getattr(self,'controller',None):
            try:self.paint_tooltip_motion()
            except Exception:
                self.hide_tooltip();self.log_error()
            return 0
        composer=getattr(self,'composer_usage',None)
        if composer:
            try:
                result=composer.handle(hwnd,msg,wp,lp)
                if result is not None:return result
            except Exception:
                composer.hide();self.log_error()
                return 0
        if msg==0x20A and hwnd==self.hwnd and self.bar and self.bar.pages>1:
            self.flip_page(-1 if C.c_short((wp>>16)&65535).value>0 else 1)
            return 0
        if msg==0x200 and hwnd in (self.hwnd,self.tooltip):
            # Wake only the existing hover timer, never the network workers.
            motion=getattr(self,'tooltip_motion',None)
            if hwnd==self.hwnd and motion and not motion[2] and self.background_hover_hit():
                self.poll_hover()  # The normal hover tick can be slower than the fade.
            elif self.background_hover_hit() and getattr(self,'hover_timer_ms',None) is None:
                self.set_hover_cadence(150);self.poll_hover()
            return 0
        if (msg==ANCHOR_READY or (msg==0x113 and wp==ANCHOR_WAKE_TIMER)) and hwnd==self.controller:
            if msg==0x113:
                self.win.u.KillTimer(self.controller,wp)
                self.composer_wake_armed=False
            if not self.closing:
                try:
                    before=composer.status() if composer else None
                    self.refresh_composer()
                    if composer and before!=composer.status():self.write_status()
                except Exception:self.log_error()
            return 0
        if msg==0x800A:
            self.apply_reset_signal_result()
            return 0
        if msg==0x800B:
            try:
                result=self.update_results.get_nowait();self.update_busy=False
                if result.get('state')=='update_available':
                    import subprocess,sys
                    from pathlib import Path
                    subprocess.Popen([str(Path(sys.executable).with_name('pythonw.exe')),str(CONFIG.with_name('update_prompt.py'))],creationflags=subprocess.CREATE_NO_WINDOW)
            except Exception:self.update_busy=False
            return 0
        if msg==0x8009:
            try:
                result=self.boundary_results.get_nowait();quota,usage,active,settlement,error=result[:5];self.boundary_busy=False
                if len(result)>5 and result[5]!=getattr(self,'quota_generation',0):
                    self.next_refresh=0
                    return 0
                if not error:
                    before=self.quota_history.view().get('lastRemaining') if self.quota_history.view() else None
                    if self.accept_quota(quota) is False:return 0
                    self.usage,self.usage_error=usage,None
                    local=item_usage(usage,'openai',max_age=max(180,3*self.config['refreshSeconds']))
                    if local is not None:local={**local,'date':usage.get('date'),'updatedAt':usage.get('updatedAt')}
                    self.quota_history.observe(quota,local,active,True,settlement);self.last_complete_sample=time.monotonic()
                    if active and not settlement and before is not None and quota.get('remaining')==before and not self.gpt_active_state:
                        self.pending_settlement={'due':time.monotonic()+60}
                    self.request_repaint();self.update_tooltip();self.publish_details();self.write_status()
            except Exception:self.boundary_busy=False;self.log_error()
            return 0
        if msg==0x8008:
            try:
                self.config_stamp=-1
                self.reload_config()
                self.write_status()
            except Exception:self.log_error()
            return 0
        if msg==0x8007:
            from sidebar_transparency import present
            box=getattr(self,'alpha_dirty',None);self.alpha_paint_pending=False
            if self.closing:return 0
            try:
                present(self,box);self.alpha_retry_due=0;self.alpha_failures=0
            except Exception:
                # A transient layered-window/GDI failure must not leave a
                # successful quota refresh visually stuck at the old value.
                self.alpha_surface_key=None
                self.alpha_failures=getattr(self,'alpha_failures',0)+1
                self.alpha_retry_due=time.monotonic()+min(30,.5*2**min(self.alpha_failures-1,6))
                self.log_error()
            return 0
        if msg==0xF and hwnd==self.hwnd:
            from native_badge import PAINTSTRUCT
            ps=PAINTSTRUCT();self.win.u.BeginPaint(hwnd,C.byref(ps))
            self.win.u.EndPaint(hwnd,C.byref(ps))
            return 0
        if msg==0x8006:
            if getattr(self,'power_ready',False):
                before=composer.status() if composer else None
                self.sync_power_mode()
                self.refresh_composer()
                if composer and before!=composer.status():self.write_status()
            return 0
        if hwnd==self.tooltip:
            if not self.tooltip_active and msg in (0x202,0x204,0x205,0x20A,0x7B):return 0
            if msg==0x202:
                x=C.c_short(lp & 65535).value/self.scale;y=C.c_short((lp>>16)&65535).value/self.scale
                index=self.hover_hit(x,y)
                if index is not None and self.hover_actions[index][1][0]!='day':self.hover_action(index)
                return 0
            if msg==0x20A:
                delta=C.c_short((wp>>16)&65535).value
                self.hover_offset=max(0,getattr(self,'hover_offset',0)+(-1 if delta>0 else 1))
                self.hover_focus=None;self.last_tooltip_text=None;self.update_tooltip();return 0
        # Handle right-click explicitly: DefWindowProc forwards context messages
        # to the foreign parent, which can swallow them once our manager closes.
        if msg in (0x204,0x205,0x7B) and hwnd in (self.hwnd,self.tooltip):
            from interaction_runtime import trace
            trace("right_click",hwnd=hwnd,message=msg)
            if msg==0x205 and getattr(self,'right_press_handled',False):
                self.right_press_handled=False;return 0
            if msg==0x204:self.right_press_handled=True
            point=W.POINT();self.win.u.GetCursorPos(C.byref(point))
            self.context_menu(hwnd,(point.x & 0xffff)|((point.y & 0xffff)<<16))
            return 0
        if msg==0x8004:
            try:
                self.month_usage,self.month_error,self.week_usage,self.week_error=self.month_results.get_nowait();self.month_busy=False
                self.update_tooltip()
            except Exception:self.log_error()
            return 0
        if msg==0x8003:
            try:
                data,error=self.usage_results.get_nowait()
                self.usage_error,self.usage_busy=error,False
                if error is None and data is not None:
                    self.usage=data
                if data and not self.test_host:
                    try:
                        updated=sync_provider_items(self.config,data)
                        if updated!=self.config:
                            self.config=updated;save_config(updated);self.config_stamp=CONFIG.stat().st_mtime_ns
                            self.geometry=None;self.layout()
                    except Exception:self.config_error='供应商模块同步暂不可用'
                self.request_repaint()
                self.update_tooltip();self.write_status()
            except Exception:self.log_error()
            return 0
        if msg==0x8005:
            self.refresh_usage();self.refresh_month();self.refresh();self.telemetry.next_trend=0;self.telemetry.next_poll=0;return 0
        if msg==0x202 and hwnd==self.hwnd:
            from interaction_runtime import trace
            trace("left_click",hwnd=hwnd)
            try:self.show_item_card()
            except Exception:
                trace("sidebar_show_failed");self.log_error()
            return 0
        if msg==0x203 and hwnd==self.hwnd:
            from interaction_runtime import trace
            trace("double_click",hwnd=hwnd)
            try:self.open_details()
            except Exception:
                trace("details_open_failed");self.log_error()
            return 0
        return super().window_proc(hwnd,msg,wp,lp)

    def publish_details(self):
        quota_read='正常' if self.valid() else '不可用'
        if self.valid() and getattr(self,'last_quota_error',None):
            quota_read='刷新失败，暂用上次读数'
        chains={}
        for item in self.config['items']:
            if item['type']!='opencodex_today':continue
            provider=item['provider'];chains[provider]={**self.telemetry.view(provider),**self.activity.details(provider),'state':('running' if self.indicators(provider)[0] else 'unknown' if self.modules.view().get('taskError') else 'idle'),'active':self.activity.count(provider),'statusSource':'codex_sessions','health':self.chain_health(provider)}
        return write_runtime_json(CONFIG.with_name('details-snapshot.json'),{'version':3,'updatedAt':time.time(),'chains':chains,'modules':self.modules.view(),'quota':self.data if self.valid() else None,'quotaHistory':self.quota_history.view(),'resetSignals':self.reset_signals.view(),'diagnostics':{'pluginVersion':PLUGIN_VERSION,'quotaRead':quota_read,'usageRead':'正常' if not self.usage_error and self.usage else '不可用','activitySource':getattr(self.activity,'source',None) or 'codex_sessions','lastBoundarySample':self.quota_history.view().get('lastBoundaryAt') if self.quota_history.view() else None}})

    def open_details(self):
        if not self.items:return
        import subprocess,sys
        from pathlib import Path
        point=W.POINT();bounds=W.RECT();self.win.u.GetCursorPos(C.byref(point));self.win.u.GetWindowRect(self.hwnd,C.byref(bounds))
        index=self.index_at(point.x-bounds.left)
        if index<0:return
        item=self.items[index]
        self.track_hover(False)
        section='chain' if item['type']=='opencodex_today' else item['type']
        self.publish_details()
        self.next_snapshot=time.time()+2
        from sidebar_modules import atomic_json
        atomic_json(CONFIG.with_name('details-request.json'),{'at':time.time(),'section':section,'provider':item.get('provider','openai')})
        process=getattr(self,'details_process',None)
        if process is not None and process.poll() is None:
            from interaction_runtime import wake
            wake(self.win,process.pid)
            return
        from interaction_runtime import trace
        trace('details_launch',section=section)
        self.details_process=subprocess.Popen([str(Path(sys.executable).with_name('pythonw.exe')),str(CONFIG.with_name('sidebar_details.py')),section,item.get('provider','openai')],creationflags=subprocess.CREATE_NO_WINDOW)

    def close(self):
        self.stop_tooltip_motion()
        composer=getattr(self,'composer_usage',None)
        if composer:composer.destroy()
        super().close()


if __name__=='__main__':
    try:SidebarPlugin().run()
    except Exception:
        import traceback
        CONFIG.with_name('sidebar-error.log').write_text(traceback.format_exc(),encoding='utf-8')
        raise

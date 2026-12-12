"""Opt-in owned popup for Windows hosts that cannot display the alpha child.

Uses the same content, DPI layout and message loop as the default sidebar.
No global topmost window, extra timer or polling worker is introduced.
"""
from sidebar_plugin import SidebarPlugin


class CompatibleSidebar(SidebarPlugin):
    owned_popup = True

    def ensure_child_front(self):
        # GetParent(popup) returns its owner, but it is not a sibling child.
        # The base repair would otherwise reorder unrelated top-level windows.
        return

if __name__=='__main__':
    try:
        CompatibleSidebar().run()
    except Exception:
        import traceback
        from sidebar_data import CONFIG
        CONFIG.with_name('sidebar-error.log').write_text(traceback.format_exc(),encoding='utf-8')
        raise

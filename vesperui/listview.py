"""Native report-mode list view."""

from .common import *  # noqa: F401,F403
from .common import _SetWndPtr
from .native import _NativeWidget
from .style import scale_color, style_of

WM_PRINT = 0x0317
WM_NCPAINT = 0x0085
WM_VSCROLL = 0x0115
WM_CAPTURECHANGED = 0x0215
SB_HORZ, SB_VERT = 0, 1
SB_LINEUP, SB_LINEDOWN = 0, 1
SB_PAGEUP, SB_PAGEDOWN = 2, 3
SB_THUMBTRACK = 5
SIF_RANGE, SIF_PAGE, SIF_POS = 0x0001, 0x0002, 0x0004
SWP_NOMOVE = 0x0002
SM_CXVSCROLL = 2
WS_HSCROLL = 0x00100000


class SCROLLINFO(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.UINT),
        ('fMask', wintypes.UINT),
        ('nMin', ctypes.c_int),
        ('nMax', ctypes.c_int),
        ('nPage', wintypes.UINT),
        ('nPos', ctypes.c_int),
        ('nTrackPos', ctypes.c_int),
    ]


user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.ShowScrollBar.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.BOOL]
user32.ShowScrollBar.restype = wintypes.BOOL
user32.GetScrollInfo.argtypes = [wintypes.HWND, ctypes.c_int,
                                 ctypes.POINTER(SCROLLINFO)]
user32.GetScrollInfo.restype = wintypes.BOOL


class ListView(_NativeWidget):
    _win_class = 'SysListView32'
    inset = 2

    def __init__(self, columns=None, rows=None, on_select=None, height=200,
                 on_edit=None):
        super().__init__()
        self.columns = list(columns or [('Column', 200)])
        self.rows = [list(row) for row in (rows or [])]
        self.on_select = on_select
        self.on_edit = on_edit
        self._height = height
        self._header_hwnd = None
        self._cd_selected = -1
        self._edit_hwnd = None
        self._edit_item = -1
        self._edit_subitem = -1
        self._edit_old = ''
        self._edit_orig = None
        self._edit_proc = WNDPROC(self._edit_wndproc)
        self._dragging_scrollbar = False
        self._scrollbar_drag_offset = 0

    def _style(self):
        return (WS_CHILD | WS_VISIBLE | WS_TABSTOP
                | LVS_REPORT | LVS_SINGLESEL | LVS_SHOWSELALWAYS)

    def _create_title(self):
        return ''

    def measure(self, app):
        return (int(400 * app.scale), int(self._height * app.scale))

    def _post_realize(self, app):
        self._header_hwnd = user32.SendMessageW(self.hwnd, LVM_GETHEADER, 0, 0)
        user32.SendMessageW(self.hwnd, LVM_SETEXTENDEDLISTVIEWSTYLE,
                            LVS_EX_FULLROWSELECT, LVS_EX_FULLROWSELECT)
        for index, (name, width) in enumerate(self.columns):
            column = LVCOLUMNW()
            column.mask = LVCF_TEXT | LVCF_WIDTH | LVCF_FMT
            column.fmt = LVCFMT_LEFT
            column.cx = int(width * app.scale)
            column.pszText = name
            SendMessagePtrW(self.hwnd, LVM_INSERTCOLUMNW, index,
                            ctypes.addressof(column))
        self._populate()
        self._apply_theme(app)
        self._install_subclass(self._subclass_proc)
        self._hide_native_scrollbar()
        self._rescale_columns(app)

    def _apply_theme(self, app):
        if not self.hwnd:
            return
        theme = style_of(app)
        # Keep the dark Explorer theme so native scrollbars match the UI,
        # while the header and client background are custom-drawn below.
        dark = is_dark(theme['windowText'])
        name = 'DarkMode_Explorer' if dark else ''
        if dark:
            allow_dark_window(self.hwnd)
        uxtheme.SetWindowTheme(self.hwnd, name, None)
        if self._header_hwnd:
            uxtheme.SetWindowTheme(self._header_hwnd, name, None)
        user32.SendMessageW(self.hwnd, LVM_SETBKCOLOR, 0,
                            COLORREF(*theme['base']))
        user32.SendMessageW(self.hwnd, LVM_SETTEXTCOLOR, 0,
                            COLORREF(*theme['windowText']))
        user32.SendMessageW(self.hwnd, LVM_SETTEXTBKCOLOR, 0,
                            COLORREF(*theme['base']))
        if self._header_hwnd:
            user32.SendMessageW(self._header_hwnd, WM_SETFONT,
                                app.get_font(13, True), 1)

    def _subclass_proc(self, hwnd, msg, wparam, lparam, uId, ref):
        if self._app:
            if msg in (WM_PAINT, WM_NCPAINT, WM_PRINT):
                self._hide_native_scrollbar()
            if msg in (WM_LBUTTONDOWN, WM_MOUSEMOVE, WM_LBUTTONUP):
                if self._handle_scrollbar_mouse(msg, lparam):
                    return 0
            elif msg == WM_CAPTURECHANGED:
                self._dragging_scrollbar = False
        result = comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
        if not self._app:
            return result
        hidden = self._hide_native_scrollbar()
        if hidden or msg == WM_SIZE:
            self._sync_header_width()
        if msg in (WM_PAINT, WM_NCPAINT):
            hdc = user32.GetWindowDC(hwnd)
            try:
                self._paint_scrollbar(hdc)
            finally:
                user32.ReleaseDC(hwnd, hdc)
        elif msg == WM_PRINT:
            self._paint_scrollbar(wparam)
        return result

    def _needs_hscroll(self):
        if not self.hwnd or not self._app:
            return False
        client = wintypes.RECT()
        if not user32.GetClientRect(self.hwnd, ctypes.byref(client)):
            return False
        metrics = self._scrollbar_metrics()
        available = max(0, client.right
                        - (metrics['bar_w'] if metrics else 0))
        total = sum(int(width * self._app.scale)
                    for _, width in self.columns)
        return total > available

    def _hide_native_scrollbar(self):
        """Hide the wide native scrollbars while keeping native scrolling."""
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return False
        style = user32.GetWindowLongW(self.hwnd, GWL_STYLE)
        hidden = False
        if style & WS_VSCROLL:
            user32.ShowScrollBar(self.hwnd, SB_VERT, False)
            hidden = True
        if (style & WS_HSCROLL) and not self._needs_hscroll():
            user32.ShowScrollBar(self.hwnd, SB_HORZ, False)
            hidden = True
        return hidden

    def _vscroll_info(self):
        if not self.hwnd:
            return None
        info = SCROLLINFO()
        info.cbSize = ctypes.sizeof(SCROLLINFO)
        info.fMask = SIF_RANGE | SIF_PAGE | SIF_POS
        if not user32.GetScrollInfo(self.hwnd, SB_VERT, ctypes.byref(info)):
            return None
        span = info.nMax - info.nMin + 1
        if info.nPage <= 0 or span <= int(info.nPage):
            return None
        return info

    def _scrollbar_width(self, app=None):
        width = user32.GetSystemMetrics(SM_CXVSCROLL)
        if width > 0:
            return width
        app = app or self._app
        scale = app.scale if app else 1.0
        return max(6, int(12 * scale))

    def _scrollbar_metrics(self):
        info = self._vscroll_info()
        if info is None or not self._app:
            return None
        client = wintypes.RECT()
        if not user32.GetClientRect(self.hwnd, ctypes.byref(client)):
            return None
        width = client.right
        height = client.bottom
        bar_w = self._scrollbar_width()
        if width <= bar_w or height < bar_w * 2 + 8:
            return None
        scale = self._app.scale
        arrow = bar_w
        track_top = arrow
        track_bottom = height - arrow
        track_h = max(1, track_bottom - track_top)
        span = max(1, info.nMax - info.nMin + 1)
        page = max(1, int(info.nPage))
        thumb_h = max(max(bar_w, int(24 * scale)),
                      int(track_h * page / span))
        thumb_h = max(1, min(track_h, thumb_h))
        max_pos = max(1, span - page)
        pos = max(0, min(max_pos, info.nPos - info.nMin))
        thumb_top = track_top + int((track_h - thumb_h) * (pos / max_pos))
        return {
            'width': width, 'height': height, 'bar_w': bar_w,
            'left': width - bar_w, 'arrow': arrow,
            'track_top': track_top, 'track_bottom': track_bottom,
            'track_h': track_h, 'thumb_h': thumb_h, 'thumb_top': thumb_top,
            'span': span, 'page': page, 'max_pos': max_pos, 'pos': pos,
        }

    def _sync_header_width(self):
        if not self.hwnd or not self._header_hwnd:
            return
        if not user32.IsWindow(self._header_hwnd):
            return
        client = wintypes.RECT()
        if not user32.GetClientRect(self.hwnd, ctypes.byref(client)):
            return
        metrics = self._scrollbar_metrics()
        desired = max(1, client.right
                     - (metrics['bar_w'] if metrics else 0))
        header_rc = wintypes.RECT()
        if not user32.GetWindowRect(self._header_hwnd,
                                    ctypes.byref(header_rc)):
            return
        current_w = header_rc.right - header_rc.left
        current_h = header_rc.bottom - header_rc.top
        if current_w != desired:
            user32.SetWindowPos(self._header_hwnd, None, 0, 0,
                                desired, current_h,
                                SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)

    def _invalidate_scrollbar(self):
        if self.hwnd and user32.IsWindow(self.hwnd):
            user32.InvalidateRect(self.hwnd, None, False)

    def _send_vscroll(self, code, pos=None):
        if pos is None:
            wparam = code
        else:
            wparam = ((pos & 0xFFFF) << 16) | code
        user32.SendMessageW(self.hwnd, WM_VSCROLL, wparam, 0)
        self._hide_native_scrollbar()
        self._invalidate_scrollbar()

    def _handle_scrollbar_mouse(self, msg, lparam):
        if not self._dragging_scrollbar and msg != WM_LBUTTONDOWN:
            return False
        metrics = self._scrollbar_metrics()
        if metrics is None:
            if self._dragging_scrollbar:
                self._dragging_scrollbar = False
                user32.ReleaseCapture()
            return False
        x = lparam & 0xFFFF
        if x >= 0x8000:
            x -= 0x10000
        y = (lparam >> 16) & 0xFFFF
        if y >= 0x8000:
            y -= 0x10000
        if msg == WM_LBUTTONDOWN:
            if x < metrics['left'] or x >= metrics['width']:
                return False
            user32.SetFocus(self.hwnd)
            arrow = metrics['arrow']
            bottom = metrics['height'] - arrow
            if y < arrow:
                self._send_vscroll(SB_LINEUP)
            elif y >= bottom:
                self._send_vscroll(SB_LINEDOWN)
            elif y < metrics['thumb_top']:
                self._send_vscroll(SB_PAGEUP)
            elif y >= metrics['thumb_top'] + metrics['thumb_h']:
                self._send_vscroll(SB_PAGEDOWN)
            else:
                self._dragging_scrollbar = True
                self._scrollbar_drag_offset = y - metrics['thumb_top']
                user32.SetCapture(self.hwnd)
                self._invalidate_scrollbar()
            return True
        if msg == WM_MOUSEMOVE:
            if not self._dragging_scrollbar:
                return False
            available = metrics['track_h'] - metrics['thumb_h']
            if available > 0:
                new_top = y - self._scrollbar_drag_offset
                ratio = (new_top - metrics['track_top']) / available
                ratio = max(0.0, min(1.0, ratio))
                new_pos = int(round(ratio * metrics['max_pos']))
                if new_pos != metrics['pos']:
                    self._send_vscroll(SB_THUMBTRACK, new_pos)
            return True
        if msg == WM_LBUTTONUP:
            if self._dragging_scrollbar:
                self._dragging_scrollbar = False
                user32.ReleaseCapture()
                self._invalidate_scrollbar()
                return True
            return x >= metrics['left'] and x < metrics['width']
        return False

    def _paint_scrollbar(self, hdc):
        """Draw the thin custom scrollbar over the hidden native one."""
        metrics = self._scrollbar_metrics()
        if metrics is None:
            return
        app = self._app
        theme = style_of(app)
        scale = app.scale
        left = metrics['left']
        bar_w = metrics['bar_w']
        height = metrics['height']
        arrow = metrics['arrow']
        track = mix(theme['window'], theme['base'], 0.45)
        fill_gradient_h(hdc, left, 0, bar_w, height,
                        mix(theme['window'], track, 0.35), track)

        arrow_color = mix(theme['windowText'], theme['mid'], 0.30)
        pen = app.get_pen(arrow_color, max(1, int(1.5 * scale)))
        old = gdi32.SelectObject(hdc, pen)
        cx = left + bar_w // 2
        half_w = max(2, int(5 * scale))
        half_h = max(1, int(2 * scale))
        up_cy = arrow // 2
        gdi32.MoveToEx(hdc, cx - half_w, up_cy + half_h, None)
        gdi32.LineTo(hdc, cx, up_cy - half_h)
        gdi32.LineTo(hdc, cx + half_w, up_cy + half_h)
        down_cy = height - arrow // 2
        gdi32.MoveToEx(hdc, cx - half_w, down_cy - half_h, None)
        gdi32.LineTo(hdc, cx, down_cy + half_h)
        gdi32.LineTo(hdc, cx + half_w, down_cy - half_h)
        gdi32.SelectObject(hdc, old)

        thumb_h = metrics['thumb_h']
        pad = min(max(2, int(3 * scale)), max(1, thumb_h // 4))
        thumb_color = (scale_color(theme, 0.60) if self._dragging_scrollbar
                       else mix(theme['panel'], theme['mid'], 0.65))
        body_h = max(2, thumb_h - 2 * pad)
        thumb_w = max(2, bar_w - 2 * pad)
        radius = max(3, min(int(6 * scale), min(thumb_w, body_h) // 2))
        thumb_left = left + pad
        thumb_right = thumb_left + thumb_w
        thumb_top = metrics['thumb_top'] + pad
        brush = app.get_brush(thumb_color)
        old_brush = gdi32.SelectObject(hdc, brush)
        old_pen = gdi32.SelectObject(hdc, gdi32.GetStockObject(NULL_PEN))
        gdi32.RoundRect(hdc, thumb_left, thumb_top,
                        thumb_right, thumb_top + body_h,
                        radius, radius)
        gdi32.SelectObject(hdc, old_pen)
        gdi32.SelectObject(hdc, old_brush)

    def _draw_header(self, lp):
        """Custom-draw the column header so it matches the dark theme."""
        if not self._app:
            return CDRF_DODEFAULT
        cd = ctypes.cast(lp, ctypes.POINTER(NMCUSTOMDRAW)).contents
        theme = style_of(self._app)
        if cd.dwDrawStage == CDDS_PREPAINT:
            rc = cd.rc
            fill_gradient_v(cd.hdc, rc.left, rc.top,
                            max(1, rc.right - rc.left),
                            max(1, rc.bottom - rc.top),
                            lighten(theme['card'], 0.03), theme['card'])
            return CDRF_NOTIFYITEMDRAW
        if cd.dwDrawStage in (CDDS_ITEMPREPAINT,
                              CDDS_ITEMPREPAINT | CDDS_SUBITEM):
            index = int(cd.dwItemSpec)
            title = self.columns[index][0] if index < len(self.columns) else ''
            rc = cd.rc
            fill_gradient_v(cd.hdc, rc.left, rc.top,
                            max(1, rc.right - rc.left),
                            max(1, rc.bottom - rc.top),
                            lighten(theme['card'], 0.03), theme['card'])
            gdi32.SetBkMode(cd.hdc, TRANSPARENT)
            gdi32.SetTextColor(cd.hdc, COLORREF(*theme['windowText']))
            font = gdi32.SelectObject(cd.hdc,
                                      self._app.get_font(13, True))
            user32.DrawTextW(cd.hdc, title, -1, ctypes.byref(rc),
                             DT_LEFT | DT_VCENTER | DT_SINGLELINE)
            gdi32.SelectObject(cd.hdc, font)
            pen = self._app.get_pen(theme['border'], 1)
            old = gdi32.SelectObject(cd.hdc, pen)
            gdi32.MoveToEx(cd.hdc, rc.left, rc.bottom - 1, None)
            gdi32.LineTo(cd.hdc, rc.right, rc.bottom - 1)
            gdi32.SelectObject(cd.hdc, old)
            return CDRF_SKIPDEFAULT
        return CDRF_DODEFAULT

    def _draw_list(self, lp):
        """Custom-draw rows with accent selection and alternating bands."""
        if not self._app:
            return CDRF_DODEFAULT
        cd = ctypes.cast(lp, ctypes.POINTER(NMLVCUSTOMDRAW)).contents
        theme = style_of(self._app)
        stage = cd.nmcd.dwDrawStage
        hdc = cd.nmcd.hdc

        if stage == CDDS_PREPAINT:
            self._cd_selected = self.get_selected_index()
            rc = cd.nmcd.rc
            user32.FillRect(hdc, ctypes.byref(rc),
                            self._app.get_brush(theme['base']))
            if not self.rows:
                gdi32.SetBkMode(hdc, TRANSPARENT)
                gdi32.SetTextColor(hdc, COLORREF(*theme['mid']))
                font = gdi32.SelectObject(hdc,
                                          self._app.get_font(13))
                user32.DrawTextW(hdc, 'No rows to display', -1,
                                 ctypes.byref(rc),
                                 DT_CENTER | DT_VCENTER | DT_SINGLELINE)
                gdi32.SelectObject(hdc, font)
                return CDRF_SKIPDEFAULT
            return CDRF_NOTIFYITEMDRAW

        if stage == CDDS_ITEMPREPAINT:
            return CDRF_NOTIFYSUBITEMDRAW

        if stage == (CDDS_ITEMPREPAINT | CDDS_SUBITEM):
            item = int(cd.nmcd.dwItemSpec)
            if not (0 <= item < len(self.rows)):
                return CDRF_DODEFAULT
            row = self.rows[item]
            subitem = cd.iSubItem
            text = row[subitem] if 0 <= subitem < len(row) else ''
            selected = (item == self._cd_selected)
            rc = cd.nmcd.rc
            width = max(1, rc.right - rc.left)
            height = max(1, rc.bottom - rc.top)
            if selected:
                fill_gradient_h(hdc, rc.left, rc.top, width, height,
                                scale_color(theme, 0.25),
                                scale_color(theme, 0.75))
                fg = theme['windowText']
            else:
                background = (theme['alternateBase'] if item % 2
                              else theme['base'])
                fill_gradient_v(hdc, rc.left, rc.top, width, height,
                                lighten(background, 0.015),
                                darken(background, 0.01))
                fg = theme['windowText']
            gdi32.SetBkMode(hdc, TRANSPARENT)
            gdi32.SetTextColor(hdc, COLORREF(*fg))
            font = gdi32.SelectObject(hdc,
                                      self._app.get_font(self.font_size))
            pad = max(4, int(6 * self._app.scale))
            text_rc = wintypes.RECT(rc.left + pad, rc.top,
                                    rc.right - pad, rc.bottom)
            user32.DrawTextW(hdc, str(text), -1, ctypes.byref(text_rc),
                             DT_LEFT | DT_VCENTER | DT_SINGLELINE)
            gdi32.SelectObject(hdc, font)
            return CDRF_SKIPDEFAULT

        return CDRF_DODEFAULT

    def _populate(self):
        for row_index, row in enumerate(self.rows):
            item = LVITEMW()
            item.mask = LVIF_TEXT
            item.iItem = row_index
            item.iSubItem = 0
            item.pszText = row[0] if row else ''
            SendMessagePtrW(self.hwnd, LVM_INSERTITEMW, 0,
                            ctypes.addressof(item))
            for subitem in range(1, len(row)):
                entry = LVITEMW()
                entry.iSubItem = subitem
                entry.pszText = row[subitem]
                SendMessagePtrW(self.hwnd, LVM_SETITEMTEXTW, row_index,
                                ctypes.addressof(entry))

    def set_rows(self, rows):
        if self._edit_hwnd:
            self._end_edit(commit=False)
        self.rows = [list(row) for row in rows]
        if self.hwnd:
            user32.SendMessageW(self.hwnd, LVM_DELETEALLITEMS, 0, 0)
            self._populate()
            if self._app:
                self._hide_native_scrollbar()
                self._rescale_columns(self._app)

    def get_selected_index(self):
        if not self.hwnd:
            return -1
        return user32.SendMessageW(self.hwnd, LVM_GETNEXTITEM,
                                   -1, LVNI_SELECTED)

    def get_selected_row(self):
        index = self.get_selected_index()
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def select(self, index):
        """Select a row programmatically (fires on_select)."""
        if not (0 <= index < len(self.rows)):
            return
        if self.hwnd:
            item = LVITEMW()
            item.stateMask = LVIS_SELECTED | LVIS_FOCUSED
            item.state = LVIS_SELECTED | LVIS_FOCUSED
            item.iItem = index
            SendMessagePtrW(self.hwnd, LVM_SETITEMSTATE, index,
                            ctypes.addressof(item))
        elif self.on_select:
            self.on_select(index, self.rows[index])

    def begin_edit(self, item, subitem=0):
        """Open an in-place editor over the given cell."""
        if not self.hwnd or not (0 <= item < len(self.rows)):
            return False
        app = self._app
        if app is None:
            return False
        if self._edit_hwnd:
            self._end_edit(commit=True)

        rc = wintypes.RECT()
        rc.left = LVIR_BOUNDS
        rc.top = int(subitem)
        SendMessagePtrW(self.hwnd, LVM_GETSUBITEMRECT, item,
                        ctypes.addressof(rc))
        width = rc.right - rc.left
        height = rc.bottom - rc.top
        if width <= 0 or height <= 0:
            return False

        inset = self._inset_px()
        x = self.x + inset + rc.left
        y = self.y + inset + rc.top
        row = self.rows[item]
        text = row[subitem] if 0 <= subitem < len(row) else ''
        edit_id = app._next_ctrl
        app._next_ctrl += 1
        edit = user32.CreateWindowExW(
            0, 'EDIT', text,
            WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_LEFT | ES_AUTOHSCROLL,
            x, y, width, height, app.hwnd, ctypes.c_void_p(edit_id),
            app.hinstance, None)
        if not edit:
            return False

        self._edit_hwnd = edit
        self._edit_item = item
        self._edit_subitem = subitem
        self._edit_old = text
        user32.SendMessageW(edit, WM_SETFONT,
                            app.get_font(self.font_size), 1)
        dark = is_dark(style_of(app)['windowText'])
        if dark:
            allow_dark_window(edit)
        uxtheme.SetWindowTheme(edit, 'DarkMode_Explorer' if dark else '', None)
        self._edit_orig = _SetWndPtr(
            edit, GWLP_WNDPROC,
            ctypes.cast(self._edit_proc, ctypes.c_void_p))
        user32.SendMessageW(edit, EM_SETSEL, 0, -1)
        user32.SetFocus(edit)
        return True

    def _end_edit(self, commit=True):
        edit = self._edit_hwnd
        if not edit:
            return
        item = self._edit_item
        subitem = self._edit_subitem
        text = None
        if commit and user32.IsWindow(edit):
            size = user32.GetWindowTextLengthW(edit)
            buffer = ctypes.create_unicode_buffer(size + 1)
            user32.GetWindowTextW(edit, buffer, size + 1)
            text = buffer.value
        self._edit_hwnd = None
        self._edit_item = self._edit_subitem = -1
        self._edit_old = ''
        if user32.IsWindow(edit):
            user32.DestroyWindow(edit)
        self._edit_orig = None
        if self.hwnd and user32.IsWindow(self.hwnd):
            user32.SetFocus(self.hwnd)
        if (commit and text is not None and 0 <= item < len(self.rows)
                and subitem >= 0):
            row = self.rows[item]
            while len(row) <= subitem:
                row.append('')
            if row[subitem] != text:
                row[subitem] = text
                self._set_item_text(item, subitem, text)
                if self.on_edit:
                    self.on_edit(item, subitem, text)
        if self._app:
            self._app.invalidate()

    def _edit_wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_KEYDOWN:
            if wp == VK_RETURN:
                self._end_edit(commit=True)
                return 0
            if wp == VK_ESCAPE:
                self._end_edit(commit=False)
                return 0
            if wp == VK_TAB:
                self._end_edit(commit=True)
                return 0
        if msg == WM_CHAR and wp in (13, 27):
            self._end_edit(commit=(wp == 13))
            return 0
        if msg == WM_KILLFOCUS:
            self._end_edit(commit=True)
            return 0
        if self._edit_orig:
            return user32.CallWindowProcW(self._edit_orig, hwnd, msg, wp, lp)
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    def _set_item_text(self, item, subitem, text):
        if not self.hwnd:
            return
        entry = LVITEMW()
        entry.iSubItem = subitem
        entry.pszText = text
        SendMessagePtrW(self.hwnd, LVM_SETITEMTEXTW, item,
                        ctypes.addressof(entry))

    def _handle_notify(self, code, lp):
        if code == NM_DBLCLK:
            nm = ctypes.cast(lp, ctypes.POINTER(NMITEMACTIVATE)).contents
            hit = LVHITTESTINFO()
            hit.pt.x = nm.ptAction.x
            hit.pt.y = nm.ptAction.y
            item = SendMessagePtrW(self.hwnd, LVM_SUBITEMHITTEST, 0,
                                   ctypes.addressof(hit))
            if item >= 0:
                self.begin_edit(item,
                                hit.iSubItem if hit.iSubItem >= 0 else 0)
            return
        if code != LVN_ITEMCHANGED:
            return
        nmlv = ctypes.cast(lp, ctypes.POINTER(NMLISTVIEW)).contents
        newly = ((nmlv.uChanged & LVIF_STATE)
                 and (nmlv.uNewState & LVIS_SELECTED)
                 and not (nmlv.uOldState & LVIS_SELECTED))
        if newly and self.on_select:
            index = nmlv.iItem
            self.on_select(index,
                           self.rows[index]
                           if 0 <= index < len(self.rows) else None)

    def _rescale_columns(self, app):
        if not self.hwnd:
            return
        widths = [int(width * app.scale) for _, width in self.columns]
        if widths:
            # Leave room for the thin scrollbar only when the list actually
            # needs to scroll, otherwise the last column fills the header.
            vsb = self._vscroll_info() is not None
            available = max(0, self.w - 2 * self._inset_px()
                            - (self._scrollbar_width(app) if vsb else 0))
            extra = max(0, available - sum(widths))
            widths[-1] += extra
        for index, width in enumerate(widths):
            user32.SendMessageW(self.hwnd, LVM_SETCOLUMNWIDTH,
                                index, width)
        self._sync_header_width()

    def _on_bounds(self):
        if self._edit_hwnd:
            self._end_edit(commit=True)
        super()._on_bounds()
        if self.hwnd and self._app:
            self._hide_native_scrollbar()
            self._rescale_columns(self._app)

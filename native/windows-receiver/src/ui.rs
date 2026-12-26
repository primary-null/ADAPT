use crate::{
    input::{self, Gesture},
    media::fit_rect,
    protocol,
    runtime::{AppState, Phase, APPROVAL_NEEDED, STATE_CHANGED, VIDEO_STARTED, VIDEO_STOPPED},
    settings,
    sky::{Rect as SkyRect, Sky},
};
use anyhow::Result;
use std::{
    cell::{Cell, RefCell},
    collections::BTreeSet,
    sync::{atomic::Ordering, Arc},
    thread::JoinHandle,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use windows::{
    core::{s, w, HRESULT, PCWSTR},
    Win32::{
        Foundation::*,
        Graphics::{
            Dwm::{DwmSetWindowAttribute, DWMWA_USE_IMMERSIVE_DARK_MODE},
            Gdi::*,
        },
        System::{ApplicationInstallationAndServicing::*, LibraryLoader::{GetModuleHandleW, GetProcAddress, LoadLibraryW}, Threading::CreateMutexW},
        UI::{
            Controls::*, HiDpi::*, Input::KeyboardAndMouse::*, Shell::{ShellExecuteW, SetWindowSubclass, RemoveWindowSubclass, DefSubclassProc},
            WindowsAndMessaging::*,
        },
    },
};

// A child module, so the menu can use what this one keeps private.
#[path = "settings_ui.rs"]
mod settings_ui;
use settings_ui::Menu;

const GEAR: usize = 101;
/// How long the question about a new phone waits before it answers itself with no.
const ASK_SECONDS: usize = 30;
const TICK: usize = 1;
const HEALTH: usize = 2;
const SKY_TIMER: usize = 3;
// Planets and stars drift slowly; only a shooting star needs smooth motion.
const SKY_CALM_MS: u32 = 100;
const SKY_METEOR_MS: u32 = 33;
// A full-size 32-bit DIB and a 32-bit static layer account for most of the cost:
// about 66 MB for a maximised 4K window, released as soon as a picture arrives.
const MAX_SKY_PIXELS: usize = 3840 * 2160;
const MAIN_CLASS: PCWSTR = w!("ADAPT Wireless DeXWindow");
const VIDEO_CLASS: PCWSTR = w!("ADAPT Wireless DeXCanvas");
const WELCOME_CLASS: PCWSTR = w!("ADAPT Wireless DeXWelcome");
const BACKGROUND: COLORREF = COLORREF(0x00100d09);
const WHITE: COLORREF = COLORREF(0x00f6f2ec);
const MUTED: COLORREF = COLORREF(0x00b8a89a);
const ACCENT: COLORREF = COLORREF(0x00f0bf74);

#[derive(Clone, Copy, PartialEq, Eq)]
struct SkyPreferences {
    effects: bool,
    remote: bool,
    contrast: bool,
}

impl SkyPreferences {
    unsafe fn read() -> Self {
        let mut effects = BOOL::default();
        let animation_query = SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION,
            0,
            Some((&mut effects as *mut BOOL).cast()),
            SYSTEM_PARAMETERS_INFO_UPDATE_FLAGS(0),
        );
        Self {
            effects: animation_query.is_ok() && effects.as_bool(),
            remote: GetSystemMetrics(SM_REMOTESESSION) != 0,
            contrast: settings_ui::high_contrast(),
        }
    }

    fn animates(self, live: bool, minimized: bool, visible: bool, closing: bool) -> bool {
        self.effects && !self.remote && !self.contrast && !live && !minimized && visible && !closing
    }
}

struct SkySurface {
    dc: HDC,
    bitmap: HBITMAP,
    previous: HGDIOBJ,
    pixels: *mut u32,
    len: usize,
    sky: Sky,
}

impl SkySurface {
    unsafe fn new(
        dc: HDC,
        w: i32,
        h: i32,
        seed: u64,
        scale: f32,
        calm: [SkyRect; 4],
    ) -> Option<Self> {
        let len = usize::try_from(w)
            .ok()?
            .checked_mul(usize::try_from(h).ok()?)?;
        if len == 0 || len > MAX_SKY_PIXELS {
            return None;
        }
        let sky = Sky::new(seed, w, h, scale, calm)?;
        let info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut pixels = std::ptr::null_mut();
        let bitmap = CreateDIBSection(dc, &info, DIB_RGB_COLORS, &mut pixels, None, 0).ok()?;
        let memory = CreateCompatibleDC(dc);
        if pixels.is_null() || memory.is_invalid() {
            let _ = DeleteObject(bitmap);
            if !memory.is_invalid() {
                let _ = DeleteDC(memory);
            }
            return None;
        }
        let previous = SelectObject(memory, bitmap);
        if previous.is_invalid() {
            let _ = DeleteDC(memory);
            let _ = DeleteObject(bitmap);
            return None;
        }
        let pixels = pixels.cast::<u32>();
        pixels.write_bytes(0, len);
        Some(Self {
            dc: memory,
            bitmap,
            previous,
            pixels,
            len,
            sky,
        })
    }

    unsafe fn render(&mut self) {
        // GDI may have queued work against the DIB before we access its bits.
        let _ = GdiFlush();
        self.sky
            .render(std::slice::from_raw_parts_mut(self.pixels, self.len));
    }

    unsafe fn blit(&self, dc: HDC, area: RECT) -> bool {
        area.right <= area.left
            || area.bottom <= area.top
            || BitBlt(
                dc,
                area.left,
                area.top,
                area.right - area.left,
                area.bottom - area.top,
                self.dc,
                area.left,
                area.top,
                SRCCOPY,
            )
            .is_ok()
    }
}

impl Drop for SkySurface {
    fn drop(&mut self) {
        unsafe {
            let _ = SelectObject(self.dc, self.previous);
            let _ = DeleteDC(self.dc);
            let _ = DeleteObject(self.bitmap);
        }
    }
}

/// The parts of a window waiting to be painted, or nothing if Windows cannot
/// list them; the caller then paints the box around them.
unsafe fn update_rects(window: HWND) -> Vec<RECT> {
    let region = CreateRectRgn(0, 0, 0, 0);
    if region.is_invalid() {
        return Vec::new();
    }
    let mut rects = Vec::new();
    if GetUpdateRgn(window, region, false) == COMPLEXREGION {
        let bytes = GetRegionData(region, 0, None) as usize;
        // u32 storage keeps the RGNDATA header and its rectangles aligned.
        let mut data = vec![0u32; bytes.div_ceil(4)];
        let header = std::mem::size_of::<RGNDATAHEADER>();
        if bytes >= header && GetRegionData(region, bytes as u32, Some(data.as_mut_ptr().cast())) as usize == bytes {
            let count = (*data.as_ptr().cast::<RGNDATAHEADER>()).nCount as usize;
            let first = data.as_ptr().cast::<u8>().add(header).cast::<RECT>();
            if count <= (bytes - header) / std::mem::size_of::<RECT>() {
                rects.extend_from_slice(std::slice::from_raw_parts(first, count));
            }
        }
    }
    let _ = DeleteObject(region);
    rects
}

struct App {
    state: Arc<AppState>,
    parent: Cell<HWND>,
    video: Cell<HWND>,
    /// The waiting screen, in front of the video view unless a picture is live.
    /// Windows never shows ordinary drawing again in a window that has presented
    /// video, so without it the last picture would stay after a session.
    cover: Cell<HWND>,
    gear: Cell<HWND>,
    dialog: Cell<HWND>,
    menu: Menu,
    regular: Cell<HFONT>,
    title: Cell<HFONT>,
    small: Cell<HFONT>,
    icon: Cell<HFONT>,
    worker: RefCell<Option<JoinHandle<()>>>,
    gesture: RefCell<Gesture>,
    keys: RefCell<BTreeSet<u8>>,
    hovered: Cell<bool>,
    down: Cell<bool>,
    previous: Cell<HWND>,
    pointer: Cell<(u16, u16)>,
    releasing: Cell<bool>,
    closing: Cell<bool>,
    animating: Cell<bool>,
    last_frames: Cell<u64>,
    last_clock: Cell<Instant>,
    fps: Cell<f64>,
    preview: bool,
    smoke: bool,
    opened: Instant,
    sky_seed: u64,
    sky_preferences: Cell<SkyPreferences>,
    sky_clock: Cell<Option<Instant>>,
    sky_elapsed: Cell<Duration>,
    sky_surface: RefCell<Option<SkySurface>>,
    sky_failed: Cell<bool>,
    sky_pace: Cell<u32>,
}

impl App {
    fn new(state: Arc<AppState>, smoke: bool, preview: bool) -> Self {
        Self {
            state,
            parent: Cell::new(HWND::default()),
            video: Cell::new(HWND::default()),
            cover: Cell::new(HWND::default()),
            gear: Cell::new(HWND::default()),
            dialog: Cell::new(HWND::default()),
            menu: Menu::default(),
            regular: Cell::new(HFONT::default()),
            title: Cell::new(HFONT::default()),
            small: Cell::new(HFONT::default()),
            icon: Cell::new(HFONT::default()),
            worker: RefCell::new(None),
            gesture: RefCell::new(Gesture::default()),
            keys: RefCell::new(BTreeSet::new()),
            hovered: Cell::new(false),
            down: Cell::new(false),
            previous: Cell::new(HWND::default()),
            pointer: Cell::new((0, 0)),
            releasing: Cell::new(false),
            closing: Cell::new(false),
            animating: Cell::new(false),
            last_frames: Cell::new(0),
            last_clock: Cell::new(Instant::now()),
            fps: Cell::new(0.0),
            preview,
            smoke,
            opened: Instant::now(),
            sky_seed: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_nanos() as u64
                ^ u64::from(std::process::id()).rotate_left(32),
            sky_preferences: Cell::new(unsafe { SkyPreferences::read() }),
            sky_clock: Cell::new(None),
            sky_elapsed: Cell::new(Duration::ZERO),
            sky_surface: RefCell::new(None),
            sky_failed: Cell::new(false),
            sky_pace: Cell::new(SKY_CALM_MS),
        }
    }
    fn scale(&self, value: i32) -> i32 {
        unsafe { value * GetDpiForWindow(self.parent.get()).max(96) as i32 / 96 }
    }
    fn contacts(&self, events: Vec<input::ContactEvent>) {
        for event in events {
            let mut down = self.down.get();
            self.state
                .send_pointer(event.x, event.y, event.down, &mut down);
            self.down.set(down);
        }
        let animate = self.gesture.borrow().active() || self.closing.get();
        if self.animating.replace(animate) != animate {
            unsafe {
                if animate {
                    SetTimer(self.parent.get(), TICK, 16, None);
                } else {
                    let _ = KillTimer(self.parent.get(), TICK);
                }
            }
        }
    }
    fn cancel_gesture(&self) {
        let events = self.gesture.borrow_mut().cancel();
        self.contacts(events);
    }
    fn release(&self, restore: bool) {
        if self.releasing.replace(true) {
            return;
        }
        let hovered = self.hovered.replace(false);
        self.cancel_gesture();
        let held = !self.keys.borrow().is_empty();
        self.keys.borrow_mut().clear();
        if hovered || held {
            self.state.release_keys();
        }
        if self.down.get() {
            let (x, y) = self.pointer.get();
            self.contacts(vec![input::ContactEvent { x, y, down: false }]);
            // After a session nobody receives that, but the button is up all the same.
            self.down.set(false);
        }
        unsafe {
            let previous = self.previous.replace(HWND::default());
            if restore
                && !previous.is_invalid()
                && previous != self.parent.get()
                && GetForegroundWindow() == self.parent.get()
            {
                let _ = SetForegroundWindow(previous);
            }
        }
        self.releasing.set(false);
    }
    fn mode(&self) -> Option<crate::protocol::VideoMode> {
        *self.state.mode.lock().unwrap()
    }
    fn point(&self, x: i32, y: i32) -> Option<(u16, u16)> {
        if !self.state.live.load(Ordering::Acquire) || !self.state.input.lock().unwrap().is_some() {
            return None;
        }
        let mode = self.mode()?;
        let mut size = RECT::default();
        unsafe {
            GetClientRect(self.video.get(), &mut size).ok()?;
        }
        let rect = fit_rect(size.right, size.bottom, mode);
        if x < rect.left || y < rect.top || x >= rect.right || y >= rect.bottom {
            return None;
        }
        Some((
            ((x - rect.left) as i64 * 32767 / (rect.right - rect.left).max(1) as i64) as u16,
            ((y - rect.top) as i64 * 32767 / (rect.bottom - rect.top).max(1) as i64) as u16,
        ))
    }
    fn hover(&self, x: i32, y: i32) {
        let Some(point) = self.point(x, y) else {
            self.release(true);
            return;
        };
        self.pointer.set(point);
        if !self.hovered.replace(true) {
            unsafe {
                self.previous.set(GetForegroundWindow());
                let _ = SetForegroundWindow(self.parent.get());
                let _ = SetFocus(self.video.get());
                let mut tracking = TRACKMOUSEEVENT {
                    cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
                    dwFlags: TME_LEAVE,
                    hwndTrack: self.video.get(),
                    dwHoverTime: 0,
                };
                let _ = TrackMouseEvent(&mut tracking);
            }
        }
        if !self.gesture.borrow().active() {
            self.contacts(vec![input::ContactEvent {
                x: point.0,
                y: point.1,
                down: self.down.get(),
            }]);
        }
    }
    fn mouse_button(&self, right: bool, down: bool) {
        if !self.hovered.get() {
            return;
        }
        let (x, y) = self.pointer.get();
        if right {
            if down {
                let events = self.gesture.borrow_mut().hold(x, y);
                self.contacts(events);
            }
        } else {
            self.cancel_gesture();
            self.contacts(vec![input::ContactEvent { x, y, down }]);
        }
    }
    fn wheel(&self, delta: i32) {
        if !self.hovered.get() || self.down.get() && !self.gesture.borrow().active() {
            return;
        }
        let Some(mode) = self.mode() else {
            return;
        };
        let (x, y) = self.pointer.get();
        let speed = self.state.settings.lock().unwrap().scroll_speed;
        let events = self
            .gesture
            .borrow_mut()
            .wheel(delta, x, y, mode.height, speed);
        self.contacts(events);
    }
    fn key(&self, vk: u32, lparam: LPARAM, down: bool) -> bool {
        if !self.hovered.get() {
            return false;
        }
        unsafe {
            if vk == VK_TAB.0 as u32 && GetKeyState(VK_MENU.0 as i32) < 0 {
                self.release(false);
                return false;
            }
            if vk == VK_ESCAPE.0 as u32
                && GetKeyState(VK_CONTROL.0 as i32) < 0
                && GetKeyState(VK_MENU.0 as i32) < 0
            {
                self.release(true);
                return true;
            }
        }
        if vk == VK_ESCAPE.0 as u32 {
            self.cancel_gesture();
        }
        let scan = ((lparam.0 as u64 >> 16) & 255) as u32;
        let extended = lparam.0 as u64 & (1 << 24) != 0;
        let Some(usage) = input::hid_key(vk, scan, extended) else {
            return false;
        };
        let mut keys = self.keys.borrow_mut();
        if down {
            keys.insert(usage);
        } else {
            keys.remove(&usage);
        }
        unsafe {
            for (modifier, usage) in [
                (VK_LCONTROL, 0xe0),
                (VK_LSHIFT, 0xe1),
                (VK_LMENU, 0xe2),
                (VK_RCONTROL, 0xe4),
                (VK_RSHIFT, 0xe5),
                (VK_RMENU, 0xe6),
            ] {
                if GetKeyState(modifier.0 as i32) < 0 {
                    keys.insert(usage);
                } else {
                    keys.remove(&usage);
                }
            }
        }
        self.state.send(protocol::keyboard(&keys));
        true
    }
    unsafe fn fonts(&self) {
        for font in [
            self.regular.get(),
            self.title.get(),
            self.small.get(),
            self.icon.get(),
        ] {
            if !font.is_invalid() {
                let _ = DeleteObject(font);
            }
        }
        self.regular.set(font(self.scale(16), 400, w!("Segoe UI")));
        self.title.set(font(self.scale(32), 600, w!("Segoe UI")));
        self.small.set(font(self.scale(13), 400, w!("Segoe UI")));
        self.icon
            .set(font(self.scale(21), 400, w!("Segoe MDL2 Assets")));
    }
    unsafe fn layout(&self) {
        let mut rect = RECT::default();
        if GetClientRect(self.parent.get(), &mut rect).is_err() {
            return;
        }
        let _ = MoveWindow(self.video.get(), 0, 0, rect.right, rect.bottom, true);
        let _ = MoveWindow(self.cover.get(), 0, 0, rect.right, rect.bottom, true);
        let _ = BringWindowToTop(self.cover.get());
        let _ = MoveWindow(
            self.gear.get(),
            rect.right - self.scale(52),
            self.scale(12),
            self.scale(36),
            self.scale(36),
            true,
        );
        let _ = BringWindowToTop(self.gear.get());
    }
    /// Show the waiting screen exactly while no picture is live.
    unsafe fn sync_cover(&self) {
        let cover = self.cover.get();
        if cover.is_invalid() { return; }
        let shown = GetWindowLongPtrW(cover, GWL_STYLE) as u32 & WS_VISIBLE.0 != 0;
        let wanted = !self.state.live.load(Ordering::Acquire);
        if shown != wanted {
            let _ = ShowWindow(cover, if wanted { SW_SHOWNA } else { SW_HIDE });
        }
    }

    unsafe fn stop_sky(&self, window: HWND) {
        if self.sky_clock.take().is_some() && !window.is_invalid() {
            let _ = KillTimer(window, SKY_TIMER);
        }
        self.sky_surface.borrow_mut().take();
        self.sky_failed.set(false);
    }

    /// Paint the sky under the settings button. Returns whether there was one.
    unsafe fn sky_behind_gear(&self, dc: HDC, rect: RECT) -> bool {
        let Ok(surface) = self.sky_surface.try_borrow() else { return false };
        let Some(surface) = surface.as_ref() else { return false };
        let mut corner = [POINT { x: rect.left, y: rect.top }];
        MapWindowPoints(self.gear.get(), self.cover.get(), &mut corner);
        BitBlt(dc, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top,
            surface.dc, corner[0].x, corner[0].y, SRCCOPY).is_ok()
    }

    unsafe fn sky_visible(&self, window: HWND) -> bool {
        !self.closing.get()
            && !IsIconic(self.parent.get()).as_bool()
            && IsWindowVisible(window).as_bool()
    }

    unsafe fn sky_animates(&self, window: HWND) -> bool {
        self.sky_preferences.get().animates(
            self.state.live.load(Ordering::Acquire),
            IsIconic(self.parent.get()).as_bool(),
            IsWindowVisible(window).as_bool(),
            self.closing.get(),
        )
    }

    unsafe fn update_sky_session(&self) {
        let mut preferences = self.sky_preferences.get();
        let remote = GetSystemMetrics(SM_REMOTESESSION) != 0;
        if preferences.remote != remote {
            preferences.remote = remote;
            self.sky_preferences.set(preferences);
            let window = self.cover.get();
            self.stop_sky(window);
            if !window.is_invalid() && !self.state.live.load(Ordering::Acquire) {
                let _ = InvalidateRect(window, None, false);
            }
        }
    }

    unsafe fn sky_tick(&self, window: HWND) {
        self.update_sky_session();
        if !self.sky_animates(window) {
            self.stop_sky(window);
            return;
        }
        let Some(previous) = self.sky_clock.get() else {
            return;
        };
        let now = Instant::now();
        if now - previous < Duration::from_millis(25) {
            return;
        }
        self.sky_clock.set(Some(now));
        let elapsed = (now - previous).min(Duration::from_millis(250));
        self.sky_elapsed.set(self.sky_elapsed.get() + elapsed);
        if let Some(surface) = self.sky_surface.borrow_mut().as_mut() {
            surface.sky.advance(elapsed);
            for rect in surface.sky.dirty() {
                let dirty = RECT {
                    left: rect.left,
                    top: rect.top,
                    right: rect.right,
                    bottom: rect.bottom,
                };
                let _ = InvalidateRect(window, Some(&dirty), false);
            }
            let pace = if surface.sky.meteor_near() { SKY_METEOR_MS } else { SKY_CALM_MS };
            // Setting the same timer again only changes its interval.
            if pace != self.sky_pace.get() && SetTimer(window, SKY_TIMER, pace, None) != 0 {
                self.sky_pace.set(pace);
            }
        }
    }

    unsafe fn welcome(&self, window: HWND) {
        // BeginPaint clears the update region and reports only the box around it.
        // The moving parts are small and far apart, so copy them one by one.
        let changed = update_rects(window);
        let mut paint = PAINTSTRUCT::default();
        let dc = BeginPaint(window, &mut paint);
        if self.state.live.load(Ordering::Acquire) || !self.sky_visible(window) {
            self.stop_sky(window);
        } else if !dc.is_invalid() {
            if changed.is_empty() {
                self.welcome_frame(window, dc, &[paint.rcPaint]);
            } else {
                self.welcome_frame(window, dc, &changed);
            }
            if self.state.live.load(Ordering::Acquire) {
                self.stop_sky(window);
            }
        }
        let _ = EndPaint(window, &paint);
    }

    unsafe fn welcome_frame(&self, window: HWND, dc: HDC, update: &[RECT]) {
        let mut surface = self.sky_surface.borrow_mut();
        if let Some(buffer) = surface.as_mut() {
            buffer.render();
            if self.state.live.load(Ordering::Acquire) {
                return;
            }
            if update.iter().all(|area| buffer.blit(dc, *area)) {
                return;
            }
            // For a failed blit, render the original welcome screen directly.
            surface.take();
            self.sky_failed.set(true);
            let _ = InvalidateRect(window, None, false);
            if self.sky_clock.take().is_some() {
                let _ = KillTimer(window, SKY_TIMER);
            }
        }
        let mut rect = RECT::default();
        if GetClientRect(window, &mut rect).is_err() || rect.right <= 0 || rect.bottom <= 0 {
            return;
        }
        let x = self.scale(56);
        let width = (rect.right - x * 2).max(self.scale(260));
        let y = (rect.bottom / 2 - self.scale(150)).max(self.scale(58));
        let phase = self.state.phase.lock().unwrap().clone();
        let error = matches!(phase, Phase::Error(_));
        let (heading, status) = match phase {
            Phase::Starting => (
                "Getting ready",
                "Starting the wireless receiver...".to_owned(),
            ),
            Phase::Ready => (
                "Your Galaxy, on your computer",
                "Ready for wireless DeX".to_owned(),
            ),
            Phase::Connecting(name) => ("Connecting", format!("Connecting to {name}...")),
            Phase::Connected => (
                "Almost there",
                "Waiting for the first picture...".to_owned(),
            ),
            Phase::Error(message) => ("Let's get connected", message),
        };
        let computer = std::env::var("COMPUTERNAME").unwrap_or_else(|_| "this PC".to_owned());
        let instructions = format!("1   Open Quick settings on your Galaxy\n2   Tap DeX, then TV or monitor\n3   Choose {computer}");
        let note = "Keep Wi-Fi on, even if your computer uses Ethernet.\nNo cable. No phone app. No USB debugging.";
        let lines = [
            (
                heading,
                self.title.get(),
                WHITE,
                0,
                52,
                DT_LEFT | DT_SINGLELINE,
            ),
            (
                &status,
                self.regular.get(),
                if error { COLORREF(0x0096a6f5) } else { ACCENT },
                60,
                128,
                DT_LEFT | DT_WORDBREAK,
            ),
            (
                &instructions,
                self.regular.get(),
                WHITE,
                145,
                255,
                DT_LEFT | DT_WORDBREAK,
            ),
            (
                note,
                self.small.get(),
                MUTED,
                275,
                335,
                DT_LEFT | DT_WORDBREAK,
            ),
        ];
        let draw = |target| {
            SetBkMode(target, TRANSPARENT);
            for (value, font, color, top, bottom, flags) in lines {
                text(
                    target,
                    font,
                    color,
                    value,
                    RECT {
                        left: x,
                        top: y + self.scale(top),
                        right: x + width,
                        bottom: y + self.scale(bottom),
                    },
                    flags,
                );
            }
        };
        if !self.sky_failed.get()
            && !self.sky_preferences.get().contrast
            && !self.state.live.load(Ordering::Acquire)
        {
            let pad = self.scale(9);
            let calm = lines.map(|(value, font, _, top, bottom, flags)| {
                // Measure the same font, wrapping and alignment as the final draw.
                let old = SelectObject(dc, font);
                let mut bounds = RECT {
                    right: width,
                    ..Default::default()
                };
                let mut value: Vec<u16> = value.encode_utf16().collect();
                let measured_height = DrawTextW(dc, &mut value, &mut bounds, flags | DT_CALCRECT);
                let _ = SelectObject(dc, old);
                let (right, height) = if measured_height == 0 {
                    (width, self.scale(bottom - top))
                } else {
                    (
                        bounds.right.min(width),
                        bounds.bottom.min(self.scale(bottom - top)),
                    )
                };
                let top = y + self.scale(top);
                SkyRect {
                    left: x - pad,
                    top: top - pad,
                    right: x + right + pad,
                    bottom: top + height + pad,
                }
            });
            if let Some(mut buffer) = SkySurface::new(
                dc,
                rect.right,
                rect.bottom,
                self.sky_seed,
                self.scale(96) as f32 / 96.0,
                calm,
            ) {
                buffer.sky.advance(self.sky_elapsed.get());
                buffer.render();
                draw(buffer.dc);
                if self.state.live.load(Ordering::Acquire) {
                    return;
                }
                let animates = self.sky_animates(window);
                let timer = animates && SetTimer(window, SKY_TIMER, SKY_CALM_MS, None) != 0;
                if animates == timer && update.iter().all(|area| buffer.blit(dc, *area)) {
                    *surface = Some(buffer);
                    // The button shows the part of the sky that lies behind it.
                    let _ = InvalidateRect(self.gear.get(), None, false);
                    if timer {
                        self.sky_pace.set(SKY_CALM_MS);
                        self.sky_clock.set(Some(Instant::now()));
                    }
                    return;
                }
                if timer { let _ = KillTimer(window, SKY_TIMER); }
            }
            self.sky_failed.set(true);
        }
        if !self.state.live.load(Ordering::Acquire) {
            settings_ui::fill(dc, &rect, BACKGROUND);
            draw(dc);
        }
    }
    /// Ask whether the waiting phone may connect. "Don't allow" is the default,
    /// and the answer when the question closes, times out or cannot be shown.
    unsafe fn ask_about_phone(&self) {
        let Some(question) = self.state.pending_approval() else { return };
        self.release(false);
        if IsIconic(self.parent.get()).as_bool() {
            let _ = ShowWindow(self.parent.get(), SW_RESTORE);
        }
        let _ = SetForegroundWindow(self.parent.get());
        let _ = FlashWindow(self.parent.get(), true);
        let owner = if self.dialog.get().is_invalid() { self.parent.get() } else { self.dialog.get() };
        let heading = wide(&format!("Allow \u{201c}{}\u{201d} to connect?", shown_name(&question.name)));
        let buttons = [
            TASKDIALOG_BUTTON { nButtonID: IDYES.0, pszButtonText: w!("Allow") },
            TASKDIALOG_BUTTON { nButtonID: IDNO.0, pszButtonText: w!("Don't allow") },
        ];
        let waiting = Waiting { state: &self.state, number: question.number };
        let config = TASKDIALOGCONFIG {
            cbSize: std::mem::size_of::<TASKDIALOGCONFIG>() as u32,
            hwndParent: owner,
            dwFlags: TDF_CALLBACK_TIMER | TDF_POSITION_RELATIVE_TO_WINDOW | TDF_ALLOW_DIALOG_CANCELLATION,
            pszWindowTitle: w!("ADAPT Wireless DeX"),
            pszMainInstruction: PCWSTR(heading.as_ptr()),
            pszContent: w!("It will show its screen in this window and receive your mouse and keyboard while you use it here. A device can choose any name, so allow it only if you just started this from your phone."),
            cButtons: buttons.len() as u32,
            pButtons: buttons.as_ptr(),
            nDefaultButton: IDNO.0,
            pszVerificationText: w!("Don't ask again for this phone"),
            pfCallback: Some(approval_timer),
            lpCallbackData: &waiting as *const Waiting as isize,
            ..Default::default()
        };
        let (mut pressed, mut remember) = (0i32, BOOL(0));
        // Looked up at run time: only version 6 of the control library has it, and
        // an ordinary build without the embedded manifest would not start otherwise.
        let shown = LoadLibraryW(w!("comctl32.dll")).ok()
            .and_then(|library| GetProcAddress(library, s!("TaskDialogIndirect")))
            .map(|address| {
                let show: TaskDialogFn = std::mem::transmute(address);
                show(&config, &mut pressed, std::ptr::null_mut(), &mut remember).is_ok()
            });
        if shown != Some(true) {
            self.state.log("Windows could not show the question about a new phone, so it was not allowed");
        }
        let allowed = shown == Some(true) && pressed == IDYES.0;
        if allowed && remember.as_bool() {
            if let Err(error) = self.change_settings(settings::Damaged::Keep, |settings| settings.remember(&question.id)) {
                self.state.log(format!("Could not remember the phone: {error:#}"));
            }
        }
        self.state.answer_approval(question.number, allowed);
    }
    unsafe fn message(&self, text: &str) {
        let text = wide(text);
        MessageBoxW(
            if self.dialog.get().is_invalid() {
                self.parent.get()
            } else {
                self.dialog.get()
            },
            PCWSTR(text.as_ptr()),
            w!("ADAPT Wireless DeX"),
            MB_OK | MB_ICONWARNING,
        );
    }
}

// Box<App> owns every window borrowing its address. Drop also runs on early
// errors and Rust unwinding, while the box allocation is still alive.
impl Drop for App {
    fn drop(&mut self) {
        unsafe { self.stop_sky(self.cover.get()) };
        self.state.running.store(false, Ordering::Release);
        self.state.disconnect.store(true, Ordering::Release);
        if let Some(worker) = self.worker.get_mut().take() {
            // Avoid logging (and potentially poisoned locks) during unwinding.
            let _ = worker.join();
        }
        unsafe {
            self.state.hwnd.store(0, Ordering::Release);
            self.state.video_hwnd.store(0, Ordering::Release);
            let windows = [
                self.dialog.replace(HWND::default()),
                self.cover.replace(HWND::default()),
                self.video.replace(HWND::default()),
                self.parent.replace(HWND::default()),
            ];
            // Detach every borrower before destruction can send messages to
            // another window. A failed DestroyWindow cannot leave a stale App.
            for window in windows {
                if !window.is_invalid() {
                    SetWindowLongPtrW(window, GWLP_USERDATA, 0);
                }
            }
            for window in windows {
                if !window.is_invalid() {
                    let _ = DestroyWindow(window);
                }
            }
            for font in [&self.regular, &self.title, &self.small, &self.icon] {
                let font = font.replace(HFONT::default());
                if !font.is_invalid() {
                    let _ = DeleteObject(font);
                }
            }
        }
    }
}

type TaskDialogFn = unsafe extern "system" fn(*const TASKDIALOGCONFIG, *mut i32, *mut i32, *mut BOOL) -> HRESULT;

struct Waiting<'a> {
    state: &'a AppState,
    number: u64,
}

/// Close the question with "Don't allow" when time is up, the receiver is
/// closing, or the phone it is about is no longer the one waiting.
unsafe extern "system" fn approval_timer(window: HWND, message: TASKDIALOG_NOTIFICATIONS, elapsed: WPARAM, _: LPARAM, data: isize) -> HRESULT {
    if message == TDN_TIMER {
        let waiting = &*(data as *const Waiting);
        let current = waiting.state.pending_approval().is_some_and(|question| question.number == waiting.number);
        if elapsed.0 >= ASK_SECONDS * 1000 || !current || !waiting.state.running.load(Ordering::Acquire) {
            SendMessageW(window, TDM_CLICK_BUTTON.0 as u32, WPARAM(IDNO.0 as usize), LPARAM(0));
        }
    }
    HRESULT(0)
}

/// A device chooses its own name: show it on one short line, without characters
/// that are invisible or reorder the text around them.
fn shown_name(name: &str) -> String {
    let hidden = |c: char| c.is_control()
        || matches!(c, '\u{ad}' | '\u{61c}' | '\u{200b}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2060}'..='\u{206f}' | '\u{feff}');
    let clean: String = name.chars().map(|c| if hidden(c) { ' ' } else { c }).collect();
    let clean = clean.split_whitespace().collect::<Vec<_>>().join(" ");
    match clean.chars().count() {
        0 => "Unnamed device".into(),
        1..=48 => clean,
        _ => clean.chars().take(47).chain(Some('\u{2026}')).collect(),
    }
}

struct InstanceMutex(HANDLE);
impl Drop for InstanceMutex {
    fn drop(&mut self) {
        unsafe { let _ = CloseHandle(self.0); }
    }
}

pub fn run(state: Arc<AppState>, preview: bool, smoke: bool, preview_settings: bool) -> Result<()> {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let _styles = VisualStyles::activate()?;
        let _mutex = if preview {
            None
        } else {
            let mutex = CreateMutexW(None, false, w!("Local\\ADAPT Wireless DeXSingleInstance"))?;
            let guard = InstanceMutex(mutex);
            if GetLastError() == ERROR_ALREADY_EXISTS {
                if let Ok(window) = FindWindowW(MAIN_CLASS, None) {
                    let _ = ShowWindow(window, SW_RESTORE);
                    let _ = SetForegroundWindow(window);
                }
                return Ok(());
            }
            Some(guard)
        };
        let common = INITCOMMONCONTROLSEX {
            dwSize: std::mem::size_of::<INITCOMMONCONTROLSEX>() as u32,
            dwICC: ICC_BAR_CLASSES,
        };
        if !InitCommonControlsEx(&common).as_bool() {
            anyhow::bail!("Windows could not initialize native controls");
        }
        let instance = HINSTANCE(GetModuleHandleW(None)?.0);
        let classes: [(PCWSTR, WNDPROC); 4] = [
            (MAIN_CLASS, Some(main_proc)),
            (VIDEO_CLASS, Some(video_proc)),
            (WELCOME_CLASS, Some(welcome_proc)),
            (settings_ui::CLASS, Some(settings_ui::settings_proc)),
        ];
        for (name, procedure) in classes {
            let class = WNDCLASSW {
                lpfnWndProc: procedure,
                hInstance: instance,
                lpszClassName: name,
                hIcon: LoadIconW(instance, PCWSTR(std::ptr::without_provenance(1)))
                    .unwrap_or_default(),
                hCursor: LoadCursorW(None, IDC_ARROW)?,
                ..Default::default()
            };
            if RegisterClassW(&class) == 0 {
                return Err(windows::core::Error::from_win32().into());
            }
        }
        let app = Box::new(App::new(state.clone(), smoke, preview));
        let settings = state.settings.lock().unwrap().clone();
        let window = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            MAIN_CLASS,
            w!("ADAPT Wireless DeX"),
            WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
            CW_USEDEFAULT,
            CW_USEDEFAULT,
            settings.window_width,
            settings.window_height,
            None,
            None,
            instance,
            Some(app.as_ref() as *const App as *const _),
        )?;
        if settings.always_on_top {
            SetWindowPos(
                window,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )?;
        }
        let dark = BOOL(1);
        let _ = DwmSetWindowAttribute(
            window,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            &dark as *const _ as *const _,
            std::mem::size_of::<BOOL>() as u32,
        );
        let _ = ShowWindow(window, if preview { SW_SHOWNOACTIVATE } else { SW_SHOW });
        if preview_settings { app.open_settings(); }
        if preview {
            state.set_phase(Phase::Error(
                "UI preview - wireless receiver is not started".into(),
            ));
            if cfg!(debug_assertions) {
                if let Ok(name) = std::env::var("ADAPT_DEX_PREVIEW_ASK") {
                    state.request_approval(&name, "");
                }
            }
        } else {
            *app.worker.borrow_mut() = Some(crate::receiver::start(state.clone()));
        }
        let mut message = MSG::default();
        loop {
            let result = GetMessageW(&mut message, None, 0, 0);
            if result.0 == 0 {
                break;
            }
            if result.0 < 0 {
                return Err(windows::core::Error::from_win32().into());
            }
            if app.menu_key(&message) { continue; }
            if !app.dialog.get().is_invalid()
                && IsDialogMessageW(app.dialog.get(), &message).as_bool()
            {
                continue;
            }
            let _ = TranslateMessage(&message);
            DispatchMessageW(&message);
        }
    }
    Ok(())
}

unsafe fn app_pointer(window: HWND, message: u32, lparam: LPARAM) -> *const App {
    if message == WM_NCCREATE {
        let create = &*(lparam.0 as *const CREATESTRUCTW);
        SetWindowLongPtrW(window, GWLP_USERDATA, create.lpCreateParams as isize);
    }
    let pointer = GetWindowLongPtrW(window, GWLP_USERDATA) as *const App;
    if !pointer.is_null() {
        let app = &*pointer;
        if message == WM_NCDESTROY {
            SetWindowLongPtrW(window, GWLP_USERDATA, 0);
            for cell in [&app.dialog, &app.cover, &app.video, &app.parent] {
                if cell.get() == window {
                    cell.set(HWND::default());
                }
            }
        }
    }
    pointer
}

unsafe extern "system" fn main_proc(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    let pointer = app_pointer(window, message, lparam);
    if pointer.is_null() {
        return DefWindowProcW(window, message, wparam, lparam);
    }
    let app = &*pointer;
    if message == WM_NCCREATE {
        app.parent.set(window);
    }
    match message {
        WM_CREATE => {
            app.parent.set(window);
            app.state.hwnd.store(window.0 as usize, Ordering::Release);
            app.fonts();
            let instance = HINSTANCE(GetModuleHandleW(None).unwrap_or_default().0);
            match CreateWindowExW(
                WINDOW_EX_STYLE(0),
                VIDEO_CLASS,
                None,
                WS_CHILD | WS_VISIBLE | WS_CLIPSIBLINGS,
                0,
                0,
                1,
                1,
                window,
                None,
                instance,
                Some(pointer.cast()),
            ) {
                Ok(video) => {
                    app.video.set(video);
                    app.state
                        .video_hwnd
                        .store(video.0 as usize, Ordering::Release);
                }
                Err(error) => {
                    app.state
                        .log(format!("Could not create the video view: {error}"));
                    return LRESULT(-1);
                }
            }
            match CreateWindowExW(WINDOW_EX_STYLE(0), WELCOME_CLASS, None, WS_CHILD | WS_VISIBLE | WS_CLIPSIBLINGS,
                0, 0, 1, 1, window, None, instance, Some(pointer.cast())) {
                Ok(cover) => app.cover.set(cover),
                Err(error) => {
                    app.state.log(format!("Could not create the waiting screen: {error}"));
                    return LRESULT(-1);
                }
            }
            match CreateWindowExW(
                WINDOW_EX_STYLE(0),
                w!("BUTTON"),
                w!("Settings"),
                WS_CHILD | WS_VISIBLE | WS_TABSTOP | WINDOW_STYLE(BS_OWNERDRAW as u32),
                0,
                0,
                36,
                36,
                window,
                HMENU(GEAR as *mut _),
                instance,
                None,
            ) {
                Ok(gear) => {
                    app.gear.set(gear);
                    settings_ui::prepare_gear(gear);
                }
                Err(error) => {
                    app.state
                        .log(format!("Could not create settings button: {error}"));
                    return LRESULT(-1);
                }
            }
            app.layout();
            SetTimer(window, HEALTH, 1000, None);
            LRESULT(0)
        }
        WM_SIZE => {
            if wparam.0 as u32 == SIZE_MINIMIZED {
                app.stop_sky(app.cover.get());
            }
            app.layout();
            LRESULT(0)
        }
        WM_SHOWWINDOW => {
            if wparam.0 == 0 {
                app.stop_sky(app.cover.get());
            } else if !app.cover.get().is_invalid() {
                let _ = InvalidateRect(app.cover.get(), None, false);
            }
            DefWindowProcW(window, message, wparam, lparam)
        }
        WM_SETTINGCHANGE | WM_DISPLAYCHANGE => {
            let preferences = SkyPreferences::read();
            let previous = app.sky_preferences.replace(preferences);
            if previous != preferences || message == WM_DISPLAYCHANGE {
                app.stop_sky(app.cover.get());
                if !app.cover.get().is_invalid() && !app.state.live.load(Ordering::Acquire) {
                    let _ = InvalidateRect(app.cover.get(), None, false);
                }
            }
            DefWindowProcW(window, message, wparam, lparam)
        }
        WM_DPICHANGED => {
            app.stop_sky(app.cover.get());
            app.fonts();
            let rect = &*(lparam.0 as *const RECT);
            let _ = SetWindowPos(
                window,
                None,
                rect.left,
                rect.top,
                rect.right - rect.left,
                rect.bottom - rect.top,
                SWP_NOZORDER | SWP_NOACTIVATE,
            );
            app.layout();
            if !app.cover.get().is_invalid() && !app.state.live.load(Ordering::Acquire) {
                let _ = InvalidateRect(app.cover.get(), None, false);
            }
            LRESULT(0)
        }
        WM_GETMINMAXINFO => {
            let info = &mut *(lparam.0 as *mut MINMAXINFO);
            info.ptMinTrackSize = POINT {
                x: app.scale(640),
                y: app.scale(480),
            };
            LRESULT(0)
        }
        WM_COMMAND if wparam.0 & 0xffff == GEAR => {
            app.open_settings();
            LRESULT(0)
        }
        WM_DRAWITEM => {
            settings_ui::draw_gear(&*(lparam.0 as *const DRAWITEMSTRUCT), app.icon.get(),
                |dc, rect| app.sky_behind_gear(dc, rect));
            LRESULT(1)
        }
        WM_TIMER => {
            if wparam.0 == TICK {
                if app.hovered.get() && app.state.live.load(Ordering::Acquire) {
                    let events = app.gesture.borrow_mut().tick();
                    app.contacts(events);
                }
                if app.closing.get() {
                    let done = app
                        .worker
                        .borrow()
                        .as_ref()
                        .is_none_or(|worker| worker.is_finished());
                    if done {
                        if let Some(worker) = app.worker.borrow_mut().take() {
                            if worker.join().is_err() {
                                app.state.log("Receiver shutdown failed");
                            }
                        }
                        let _ = DestroyWindow(window);
                    }
                }
            } else if wparam.0 == HEALTH {
                app.update_sky_session();
                // The messages that normally do this can be lost when the queue is full.
                app.sync_cover();
                app.state.write_status();
                if !app.closing.get() && settings::data_dir().is_ok_and(|p| p.join("stop.request").is_file()) {
                    let _ = PostMessageW(window, WM_CLOSE, WPARAM(0), LPARAM(0));
                    return LRESULT(0);
                }
                if app.smoke && app.opened.elapsed().as_secs() >= 4 {
                    let _ = PostMessageW(window, WM_CLOSE, WPARAM(0), LPARAM(0));
                }
                let count = app.state.frames.load(Ordering::Acquire);
                let elapsed = app
                    .last_clock
                    .replace(Instant::now())
                    .elapsed()
                    .as_secs_f64()
                    .max(0.001);
                let previous = app.last_frames.replace(count);
                app.fps.set(count.saturating_sub(previous) as f64 / elapsed);
            }
            LRESULT(0)
        }
        APPROVAL_NEEDED => {
            app.ask_about_phone();
            LRESULT(0)
        }
        STATE_CHANGED | VIDEO_STARTED | VIDEO_STOPPED => {
            app.stop_sky(app.cover.get());
            if message == VIDEO_STOPPED {
                app.release(false);
                app.last_frames.set(0);
                app.fps.set(0.0);
            }
            if message == VIDEO_STARTED {
                let _ = InvalidateRect(app.gear.get(), None, false);
            }
            app.sync_cover();
            if !app.state.live.load(Ordering::Acquire) {
                let _ = InvalidateRect(app.cover.get(), None, false);
            }
            LRESULT(0)
        }
        WM_KEYDOWN | WM_SYSKEYDOWN | WM_KEYUP | WM_SYSKEYUP => {
            if app.key(wparam.0 as u32, lparam, message == WM_KEYDOWN || message == WM_SYSKEYDOWN) {
                LRESULT(0)
            } else {
                DefWindowProcW(window, message, wparam, lparam)
            }
        }
        WM_ACTIVATE if wparam.0 & 0xffff == WA_INACTIVE as usize => {
            app.release(false);
            LRESULT(0)
        }
        WM_CLOSE => {
            if !app.closing.replace(true) {
                app.stop_sky(app.cover.get());
                app.release(false);
                app.close_settings();
                if !app.smoke {
                    let mut placement = WINDOWPLACEMENT {
                        length: std::mem::size_of::<WINDOWPLACEMENT>() as u32,
                        ..Default::default()
                    };
                    if GetWindowPlacement(window, &mut placement).is_ok() {
                        let width =
                            placement.rcNormalPosition.right - placement.rcNormalPosition.left;
                        let height =
                            placement.rcNormalPosition.bottom - placement.rcNormalPosition.top;
                        if let Err(error) = app.change_settings(settings::Damaged::Keep, |settings| {
                            settings.window_width = width.clamp(640, 8192);
                            settings.window_height = height.clamp(480, 8192);
                        }) {
                            app.state
                                .log(format!("Could not remember window size: {error:#}"));
                        }
                    }
                }
                app.state.running.store(false, Ordering::Release);
                app.state.disconnect.store(true, Ordering::Release);
                let _ = EnableWindow(app.gear.get(), false);
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            PostQuitMessage(0);
            LRESULT(0)
        }
        _ => DefWindowProcW(window, message, wparam, lparam),
    }
}

unsafe extern "system" fn welcome_proc(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let pointer = app_pointer(window, message, lparam);
    if pointer.is_null() {
        return DefWindowProcW(window, message, wparam, lparam);
    }
    let app = &*pointer;
    if message == WM_NCCREATE {
        app.cover.set(window);
    }
    match message {
        WM_SIZE | WM_DESTROY => {
            app.stop_sky(window);
            if message == WM_SIZE && app.sky_visible(window) && !app.state.live.load(Ordering::Acquire) {
                let _ = InvalidateRect(window, None, false);
            }
            DefWindowProcW(window, message, wparam, lparam)
        }
        WM_SHOWWINDOW => {
            if wparam.0 == 0 {
                app.stop_sky(window);
            } else {
                let _ = InvalidateRect(window, None, false);
            }
            DefWindowProcW(window, message, wparam, lparam)
        }
        WM_TIMER if wparam.0 == SKY_TIMER => {
            app.sky_tick(window);
            LRESULT(0)
        }
        WM_PAINT => {
            app.welcome(window);
            LRESULT(0)
        }
        WM_ERASEBKGND => LRESULT(1),
        _ => DefWindowProcW(window, message, wparam, lparam),
    }
}

unsafe extern "system" fn video_proc(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    let pointer = app_pointer(window, message, lparam);
    if pointer.is_null() {
        return DefWindowProcW(window, message, wparam, lparam);
    }
    let app = &*pointer;
    if message == WM_NCCREATE {
        app.video.set(window);
    }
    let x = (lparam.0 & 0xffff) as i16 as i32;
    let y = ((lparam.0 >> 16) & 0xffff) as i16 as i32;
    match message {
        // Only the video itself is drawn here.
        WM_PAINT => {
            let _ = ValidateRect(window, None);
            LRESULT(0)
        }
        WM_ERASEBKGND => LRESULT(1),
        WM_MOUSEMOVE => {
            app.hover(x, y);
            LRESULT(0)
        }
        WM_MOUSELEAVE => {
            app.release(true);
            LRESULT(0)
        }
        WM_LBUTTONDOWN => {
            app.hover(x, y);
            app.mouse_button(false, true);
            LRESULT(0)
        }
        WM_LBUTTONUP => {
            app.mouse_button(false, false);
            LRESULT(0)
        }
        WM_RBUTTONDOWN => {
            app.hover(x, y);
            app.mouse_button(true, true);
            LRESULT(0)
        }
        WM_RBUTTONUP | WM_CONTEXTMENU => LRESULT(0),
        WM_MOUSEWHEEL => {
            let mut point = POINT { x, y };
            let _ = ScreenToClient(window, &mut point);
            app.hover(point.x, point.y);
            app.wheel(((wparam.0 >> 16) & 0xffff) as i16 as i32);
            LRESULT(0)
        }
        WM_KEYDOWN | WM_SYSKEYDOWN | WM_KEYUP | WM_SYSKEYUP => {
            if app.key(
                wparam.0 as u32,
                lparam,
                message == WM_KEYDOWN || message == WM_SYSKEYDOWN,
            ) {
                LRESULT(0)
            } else {
                DefWindowProcW(window, message, wparam, lparam)
            }
        }
        _ => DefWindowProcW(window, message, wparam, lparam),
    }
}

unsafe fn font(height: i32, weight: i32, name: PCWSTR) -> HFONT {
    CreateFontW(
        -height,
        0,
        0,
        0,
        weight,
        0,
        0,
        0,
        DEFAULT_CHARSET.0 as u32,
        OUT_DEFAULT_PRECIS.0 as u32,
        CLIP_DEFAULT_PRECIS.0 as u32,
        CLEARTYPE_QUALITY.0 as u32,
        DEFAULT_PITCH.0 as u32,
        name,
    )
}

unsafe fn text(
    dc: HDC,
    font: HFONT,
    color: COLORREF,
    value: &str,
    mut rect: RECT,
    flags: DRAW_TEXT_FORMAT,
) {
    let previous = SelectObject(dc, font);
    SetTextColor(dc, color);
    let mut value: Vec<u16> = value.encode_utf16().collect();
    DrawTextW(dc, &mut value, &mut rect, flags);
    SelectObject(dc, previous);
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(Some(0)).collect()
}

struct VisualStyles(HANDLE, usize);
impl VisualStyles {
    unsafe fn activate() -> Result<Self> {
        // The exact same manifest used by resource_stamp is available in ordinary
        // builds too. Explicit activation also works when a manifest is embedded.
        let path = settings::data_dir()?.join("visual-styles.manifest");
        std::fs::write(&path, include_bytes!("../app.manifest"))?;
        let source = wide(&path.to_string_lossy());
        let handle = CreateActCtxW(&ACTCTXW {
            cbSize: std::mem::size_of::<ACTCTXW>() as u32,
            dwFlags: 0, lpSource: PCWSTR(source.as_ptr()), ..Default::default()
        })?;
        let mut cookie = 0;
        if let Err(error) = ActivateActCtx(handle, &mut cookie) {
            ReleaseActCtx(handle);
            return Err(error.into());
        }
        Ok(Self(handle, cookie))
    }
}
impl Drop for VisualStyles {
    fn drop(&mut self) {
        unsafe {
            let _ = DeactivateActCtx(0, self.1);
            ReleaseActCtx(self.0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::shown_name;

    #[test]
    fn sky_timer_obeys_visibility_video_and_accessibility() {
        use super::SkyPreferences;

        let enabled = SkyPreferences {
            effects: true,
            remote: false,
            contrast: false,
        };
        assert!(enabled.animates(false, false, true, false));
        assert!(!enabled.animates(true, false, true, false));
        assert!(!enabled.animates(false, true, true, false));
        assert!(!enabled.animates(false, false, false, false));
        assert!(!enabled.animates(false, false, true, true));
        for preferences in [
            SkyPreferences {
                effects: false,
                ..enabled
            },
            SkyPreferences {
                remote: true,
                ..enabled
            },
            SkyPreferences {
                contrast: true,
                ..enabled
            },
        ] {
            assert!(!preferences.animates(false, false, true, false));
        }
    }

    #[test]
    fn a_button_held_when_the_session_ends_is_let_go() {
        let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-held-button", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        let state = super::AppState::in_directory(Default::default(), directory.clone(), false).unwrap();
        {
            let app = super::App::new(state.clone(), false, true);
            assert!(state.mode.lock().unwrap().is_none(), "no session: nothing can be sent");
            app.down.set(true);
            app.release(false);
            assert!(!app.down.get());
        }
        drop(state);
        let _ = std::fs::remove_dir_all(&directory);
    }

    #[test]
    fn a_device_cannot_disguise_the_question_with_its_name() {
        assert_eq!(shown_name("Galaxy Z Fold3"), "Galaxy Z Fold3");
        assert_eq!(shown_name("Phone\r\n\r\nClick Allow"), "Phone Click Allow");
        assert_eq!(shown_name("a\u{202e}b\u{200b}c"), "a b c");
        assert_eq!(shown_name(" \u{2066}\t"), "Unnamed device");
        let long = shown_name(&"x".repeat(500));
        assert_eq!(long.chars().count(), 48);
        assert!(long.ends_with('\u{2026}'));
    }
}

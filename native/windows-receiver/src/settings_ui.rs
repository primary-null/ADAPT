//! The settings menu: a modal window of real Win32 controls on six cards.
//!
//! `plan` places everything from measured text and has no side effects. `App`
//! applies the plan, keeps the live texts current and saves. Choices (list,
//! slider, check boxes) are kept by Save; the buttons on the cards act at once.

use super::*;
use crate::{audio, protocol::VideoMode, settings::{Damaged, Quality, Settings}};

pub(super) const CLASS: PCWSTR = w!("ADAPT Wireless DeXSettings");

const SAVE: usize = 102;
const CANCEL: usize = 103;
const LOG: usize = 104;
const DISCONNECT: usize = 105;
const FORGET: usize = 106;
const QUALITY: usize = 201;
const SPEED: usize = 202;
const TOP: usize = 203;
const SOUND: usize = 204;
const ASK: usize = 209;
const QUALITY_LABEL: usize = 301;
const QUALITY_NOTE: usize = 302;
const SPEED_LABEL: usize = 303;
const SPEED_VALUE: usize = 304;
const SPEED_SLOW: usize = 305;
const SPEED_FAST: usize = 306;
const SPEED_NOTE: usize = 307;
const SOUND_LABEL: usize = 308;
const SOUND_NOTE: usize = 309;
const CONNECTION_LABEL: usize = 310;
const CONNECTION_INFO: usize = 311;
const PHONES_LABEL: usize = 312;
const ASK_NOTE: usize = 313;
const PHONES_INFO: usize = 314;
const TOP_LABEL: usize = 315;
const SAVE_NOTE: usize = 316;

const TIMER: usize = 3;
const TBM_GETPOS: u32 = WM_USER;
const SS_RIGHT: u32 = 0x02;
const SS_NOPREFIX: u32 = 0x80;
const STYLE: WINDOW_STYLE = WINDOW_STYLE(WS_OVERLAPPED.0 | WS_CAPTION.0 | WS_SYSMENU.0 | WS_CLIPCHILDREN.0);
const CHEVRON: &str = "\u{e70d}";
const CHECK: &str = "\u{e73e}";

const QUALITIES: [(Quality, &str); 3] = [
    (Quality::FullHd60, "1080p, up to 60 FPS (recommended)"),
    (Quality::FullHd30, "1080p, up to 30 FPS"),
    (Quality::Hd60, "720p, up to 60 FPS"),
];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Kind {
    Label,
    /// Text of its own: "&" is an ordinary character.
    Plain,
    PlainRight,
    List,
    Slider,
    Check,
    Button,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Face {
    Body,
    Heading,
    Small,
}

/// Every control, in reading order: down the left column, down the right one,
/// then the bottom row. Tab follows this order, and a label comes directly before
/// the list or slider it names, which is how Windows finds that control's name.
const CONTROLS: [(usize, Kind, Face, &str); 26] = [
    (QUALITY_LABEL, Kind::Label, Face::Heading, "Picture &quality"),
    (QUALITY, Kind::List, Face::Body, ""),
    (QUALITY_NOTE, Kind::Plain, Face::Small, "Used the next time a phone connects. The phone decides the actual FPS (pictures per second)."),
    (SPEED_LABEL, Kind::Label, Face::Heading, "&Mouse scroll speed"),
    (SPEED, Kind::Slider, Face::Body, ""),
    (SPEED_VALUE, Kind::PlainRight, Face::Small, ""),
    (SPEED_SLOW, Kind::Plain, Face::Small, "Slow"),
    (SPEED_FAST, Kind::PlainRight, Face::Small, "Fast"),
    (SPEED_NOTE, Kind::Plain, Face::Small, "The wheel scrolls smoothly. A right-click works like a long press on the phone."),
    (SOUND_LABEL, Kind::Plain, Face::Heading, "Sound"),
    (SOUND, Kind::Check, Face::Body, "&Play the phone's sound on this PC"),
    (SOUND_NOTE, Kind::Plain, Face::Small, ""),
    (CONNECTION_LABEL, Kind::Plain, Face::Heading, "Connection"),
    (CONNECTION_INFO, Kind::Plain, Face::Body, ""),
    (DISCONNECT, Kind::Button, Face::Body, "&Disconnect"),
    (LOG, Kind::Button, Face::Body, "Open &log file"),
    (PHONES_LABEL, Kind::Plain, Face::Heading, "Phones"),
    (ASK, Kind::Check, Face::Body, "&Ask before a new phone connects"),
    (ASK_NOTE, Kind::Plain, Face::Small, ""),
    (PHONES_INFO, Kind::Plain, Face::Small, ""),
    (FORGET, Kind::Button, Face::Body, "&Forget phones..."),
    (TOP_LABEL, Kind::Plain, Face::Heading, "Window"),
    (TOP, Kind::Check, Face::Body, "&Keep this window on top"),
    (SAVE_NOTE, Kind::Plain, Face::Small, "Choose Save to keep your changes. The buttons above work right away."),
    (CANCEL, Kind::Button, Face::Body, "&Cancel"),
    (SAVE, Kind::Button, Face::Heading, "&Save"),
];

fn label(id: usize) -> &'static str {
    CONTROLS.iter().find(|control| control.0 == id).map_or("", |control| control.3)
}

// ---- What the menu says ----

/// The value a run-time override forces, or `None` when the saved setting decides.
fn audio_override(value: Option<&str>) -> Option<bool> {
    let on = audio::enabled(false, value);
    (on == audio::enabled(true, value)).then_some(on)
}

fn sound_note(forced: Option<bool>) -> &'static str {
    match forced {
        None => "Experimental. Used the next time a phone connects.",
        Some(true) => "Turned on by the way this program was started.",
        Some(false) => "Turned off by the way this program was started.",
    }
}

fn ask_note(forced: Option<bool>, asks: bool) -> &'static str {
    match (forced, asks) {
        (Some(true), _) => "Turned on by the way this program was started.",
        (Some(false), _) => "Turned off by the way this program was started.",
        (None, true) => "Remembered phones connect without asking.",
        (None, false) => "Any phone nearby may connect without asking.",
    }
}

fn phones(count: usize) -> String {
    if count == 1 { "1 phone".into() } else { format!("{count} phones") }
}

fn phones_text(remembered: usize, forgotten: usize) -> String {
    match (remembered, forgotten) {
        (0, 0) => "No phones remembered".into(),
        (0, gone) => format!("Done, {} forgotten", phones(gone)),
        (count, _) => format!("{} remembered", phones(count)),
    }
}

fn forget_question(count: usize, asks: bool) -> String {
    let it = if count == 1 { "it" } else { "they" };
    let what = if asks {
        format!("You will be asked again before {it} can connect.")
    } else {
        "Phones can still connect, because asking is turned off.".into()
    };
    format!("Forget {} remembered on this PC?\n\n{what} A phone that is connected now stays connected.", phones(count))
}

fn speed_text(speed: u32) -> String {
    let normal = Settings::default().scroll_speed;
    match speed.cmp(&normal) {
        std::cmp::Ordering::Less => format!("Slower ({speed})"),
        std::cmp::Ordering::Equal => format!("Normal ({speed})"),
        std::cmp::Ordering::Greater => format!("Faster ({speed})"),
    }
}

fn connection_text(mode: Option<VideoMode>, fps: f64, active: bool, ending: bool) -> String {
    match mode {
        _ if active && ending => "Disconnecting...".into(),
        Some(mode) => format!("Connected: {} x {}, {} FPS selected\nLive now: {fps:.1} FPS", mode.width, mode.height, mode.fps),
        None if active => "A phone is connecting...".into(),
        None => "Not connected".into(),
    }
}

// ---- What the user chose ----

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct Choices {
    quality: Quality,
    scroll_speed: u32,
    always_on_top: bool,
    ask: bool,
    audio: bool,
}

impl Choices {
    fn of(settings: &Settings) -> Self {
        Self {
            quality: settings.quality,
            scroll_speed: settings.scroll_speed,
            always_on_top: settings.always_on_top,
            ask: settings.ask_before_connecting,
            audio: settings.audio,
        }
    }
    /// Write what differs from `opened`, the values the menu started with. What
    /// the user left alone keeps the value it has now.
    fn write(&self, opened: &Choices, settings: &mut Settings) {
        if self.quality != opened.quality { settings.quality = self.quality; }
        if self.scroll_speed != opened.scroll_speed { settings.scroll_speed = self.scroll_speed; }
        if self.always_on_top != opened.always_on_top { settings.always_on_top = self.always_on_top; }
        if self.ask != opened.ask { settings.ask_before_connecting = self.ask; }
        if self.audio != opened.audio { settings.audio = self.audio; }
    }
}

// ---- Layout ----

struct Plan {
    width: i32,
    height: i32,
    cards: Vec<RECT>,
    places: Vec<(usize, RECT)>,
    /// Height of one line of the list, and of the slider's thumb.
    row: i32,
    thumb: i32,
}

/// Place every control for `dpi`. `measure` returns the size of a text in a face
/// when wrapped at a width.
fn plan(dpi: i32, compact: bool, measure: &dyn Fn(Face, &str, i32) -> (i32, i32)) -> Plan {
    const WIDE: i32 = 100_000;
    let s = |n: i32| (n * dpi + 48) / 96;
    let (margin, gap, pad, small_gap) = if compact { (s(10), s(8), s(9), s(2)) } else { (s(18), s(12), s(14), s(5)) };
    let line = measure(Face::Body, "Ag", WIDE).1;
    let heading = measure(Face::Heading, "Ag", WIDE).1;
    let note = measure(Face::Small, "Ag", WIDE).1;
    let row = line + if compact { s(8) } else { s(13) };
    let check = line + if compact { s(4) } else { s(8) };
    let wide = |face, text: &str| measure(face, text, WIDE).0;
    let button = |id| wide(if id == SAVE { Face::Heading } else { Face::Body }, label(id)) + s(28);

    let list = QUALITIES.iter().map(|(_, text)| wide(Face::Body, text)).max().unwrap_or(0) + line * 2;
    let checks = [SOUND, ASK, TOP].into_iter().map(|id| wide(Face::Body, label(id))).max().unwrap_or(0) + line * 2;
    let actions = button(DISCONNECT) + gap + button(LOG);
    let live = wide(Face::Body, "Connected: 1920 x 1080, 60 FPS selected");
    let inner = [s(330), list, checks, actions, live].into_iter().max().unwrap_or(0);
    let column = inner + pad * 2;
    let width = margin * 2 + column * 2 + gap;
    let wrapped = |texts: &[&str], w| texts.iter().map(|text| measure(Face::Small, text, w).1).max().unwrap_or(note);

    let mut cards = Vec::new();
    let mut places = Vec::new();
    let at = |x, y, w, h| RECT { left: x, top: y, right: x + w, bottom: y + h };

    // The outline of a check box with the keyboard lies outside its box.
    let edge = s(3).max(2);

    // Left column: what Save keeps about picture, mouse and sound.
    let x = margin + pad;
    let mut y = margin;
    let mut top = y;
    let mut close = |top: i32, bottom: i32, left: i32| {
        cards.push(at(left, top, column, bottom + pad - top));
        bottom + pad + gap
    };
    y += pad;
    places.push((QUALITY_LABEL, at(x, y, inner, heading)));
    y += heading + small_gap;
    places.push((QUALITY, at(x, y, inner, row)));
    y += row + small_gap;
    let h = wrapped(&[label(QUALITY_NOTE)], inner);
    places.push((QUALITY_NOTE, at(x, y, inner, h)));
    y = close(top, y + h, margin);

    top = y;
    y += pad;
    let value = ["Slower (888)", "Normal (888)", "Faster (888)"].iter().map(|text| wide(Face::Small, text)).max().unwrap_or(0) + s(4);
    places.push((SPEED_LABEL, at(x, y, inner - value, heading)));
    places.push((SPEED_VALUE, at(x + inner - value, y + (heading - note).max(0), value, note)));
    y += heading + small_gap;
    let ends = wide(Face::Small, label(SPEED_SLOW)).max(wide(Face::Small, label(SPEED_FAST))) + s(4);
    let end_y = y + (check - note) / 2;
    places.push((SPEED_SLOW, at(x, end_y, ends, note)));
    places.push((SPEED, at(x + ends, y, inner - ends * 2, check)));
    places.push((SPEED_FAST, at(x + inner - ends, end_y, ends, note)));
    y += check + small_gap;
    let h = wrapped(&[label(SPEED_NOTE)], inner);
    places.push((SPEED_NOTE, at(x, y, inner, h)));
    y = close(top, y + h, margin);

    top = y;
    y += pad;
    places.push((SOUND_LABEL, at(x, y, inner, heading)));
    y += heading + small_gap;
    places.push((SOUND, at(x - edge, y, inner + edge, check)));
    y += check;
    let h = wrapped(&[sound_note(None), sound_note(Some(true)), sound_note(Some(false))], inner);
    places.push((SOUND_NOTE, at(x, y, inner, h)));
    let left_end = close(top, y + h, margin) - gap;

    // Right column: the phones, and the window.
    let card = margin + column + gap;
    let x = card + pad;
    y = margin;
    top = y;
    y += pad;
    places.push((CONNECTION_LABEL, at(x, y, inner, heading)));
    y += heading + small_gap;
    // Always two lines, so nothing moves when a phone connects.
    places.push((CONNECTION_INFO, at(x, y, inner, line * 2)));
    y += line * 2 + small_gap * 2;
    places.push((DISCONNECT, at(x, y, button(DISCONNECT), row)));
    places.push((LOG, at(x + button(DISCONNECT) + gap, y, button(LOG), row)));
    y = close(top, y + row, card);

    top = y;
    y += pad;
    places.push((PHONES_LABEL, at(x, y, inner, heading)));
    y += heading + small_gap;
    places.push((ASK, at(x - edge, y, inner + edge, check)));
    y += check;
    let h = wrapped(&[ask_note(None, true), ask_note(None, false), ask_note(Some(true), true), ask_note(Some(false), true)], inner);
    places.push((ASK_NOTE, at(x, y, inner, h)));
    y += h + small_gap * 2;
    let forget = button(FORGET);
    let beside = inner - forget - gap;
    let h = [phones_text(88, 0), phones_text(1, 0), phones_text(0, 88)].iter()
        .map(|text| measure(Face::Small, text, beside).1).max().unwrap_or(note);
    let tall = h.max(row);
    places.push((PHONES_INFO, at(x, y + (tall - h) / 2, beside, h)));
    places.push((FORGET, at(x + inner - forget, y + (tall - row) / 2, forget, row)));
    y = close(top, y + tall, card);

    top = y;
    y += pad;
    places.push((TOP_LABEL, at(x, y, inner, heading)));
    y += heading + small_gap;
    places.push((TOP, at(x - edge, y, inner + edge, check)));
    let right_end = close(top, y + check, card) - gap;

    // Both columns end on the same line.
    let end = left_end.max(right_end);
    for (index, bottom) in [(2, left_end), (5, right_end)] {
        if bottom < end { cards[index].bottom = end; }
    }

    let y = end + gap;
    let (cancel, save) = (button(CANCEL).max(s(96)), button(SAVE).max(s(96)));
    let save_x = width - margin - save;
    let cancel_x = save_x - gap - cancel;
    let beside = cancel_x - margin - gap;
    let h = measure(Face::Small, label(SAVE_NOTE), beside).1;
    let tall = h.max(row);
    places.push((SAVE_NOTE, at(margin, y + (tall - h) / 2, beside, h)));
    places.push((CANCEL, at(cancel_x, y + (tall - row) / 2, cancel, row)));
    places.push((SAVE, at(save_x, y + (tall - row) / 2, save, row)));
    Plan { width, height: y + tall + margin, cards, places, row, thumb: (check - s(4)).max(s(14)) }
}

/// The fonts of the open menu.
struct Fonts {
    body: HFONT,
    heading: HFONT,
    small: HFONT,
    icons: HFONT,
}

impl Fonts {
    unsafe fn new(dpi: i32) -> Self {
        let s = |n: i32| (n * dpi + 48) / 96;
        Self {
            body: font(s(15), 400, w!("Segoe UI")),
            heading: font(s(15), 600, w!("Segoe UI")),
            small: font(s(13), 400, w!("Segoe UI")),
            icons: font(s(12), 400, w!("Segoe MDL2 Assets")),
        }
    }
    fn face(&self, face: Face) -> HFONT {
        match face {
            Face::Body => self.body,
            Face::Heading => self.heading,
            Face::Small => self.small,
        }
    }
}

impl Drop for Fonts {
    fn drop(&mut self) {
        for font in [self.body, self.heading, self.small, self.icons] {
            unsafe { let _ = DeleteObject(font); }
        }
    }
}

/// The most comfortable layout that fits `available`: first closer together,
/// then smaller, so that no button is ever outside the screen.
unsafe fn fit(dc: HDC, dpi: i32, available: (i32, i32)) -> (Fonts, Plan) {
    let mut size = dpi;
    let mut compact = false;
    loop {
        let fonts = Fonts::new(size);
        let plan = plan(size, compact, &|face, text, width| {
            let rect = measured(dc, fonts.face(face), text, width);
            (rect.right, rect.bottom)
        });
        if plan.width <= available.0 && plan.height <= available.1 || size <= 60 {
            return (fonts, plan);
        }
        if compact { size -= 6; }
        compact = true;
    }
}

/// Where a window of `size` goes: over the middle of `over`, but inside `work`.
fn inside(size: (i32, i32), over: RECT, work: RECT) -> (i32, i32) {
    let along = |size: i32, from: i32, to: i32, low: i32, high: i32| (from + (to - from - size) / 2).min(high - size).max(low);
    (along(size.0, over.left, over.right, work.left, work.right), along(size.1, over.top, over.bottom, work.top, work.bottom))
}

unsafe fn work_area(window: HWND) -> RECT {
    let mut info = MONITORINFO { cbSize: std::mem::size_of::<MONITORINFO>() as u32, ..Default::default() };
    let _ = GetMonitorInfoW(MonitorFromWindow(window, MONITOR_DEFAULTTONEAREST), &mut info);
    info.rcWork
}

// ---- Colours ----

#[derive(Clone, Copy)]
struct Palette {
    contrast: bool,
    background: COLORREF,
    card: COLORREF,
    card_border: COLORREF,
    control: COLORREF,
    hover: COLORREF,
    pressed: COLORREF,
    border: COLORREF,
    text: COLORREF,
    note: COLORREF,
    disabled: COLORREF,
    accent: COLORREF,
    accent_hover: COLORREF,
    accent_pressed: COLORREF,
    on_accent: COLORREF,
    warning: COLORREF,
}

impl Palette {
    unsafe fn current() -> Self {
        let preview = cfg!(debug_assertions) && std::env::var_os("ADAPT_DEX_PREVIEW_CONTRAST").is_some();
        if preview || high_contrast() { Self::system() } else { Self::dark() }
    }
    fn dark() -> Self {
        Self {
            contrast: false,
            background: BACKGROUND,
            card: COLORREF(0x001e1712),
            card_border: COLORREF(0x00362c24),
            control: COLORREF(0x00352a22),
            hover: COLORREF(0x00473a30),
            pressed: COLORREF(0x00574a40),
            border: COLORREF(0x00665749),
            text: WHITE,
            note: MUTED,
            disabled: COLORREF(0x00857769),
            accent: ACCENT,
            accent_hover: COLORREF(0x00ffd098),
            accent_pressed: COLORREF(0x00d0a060),
            on_accent: BACKGROUND,
            warning: COLORREF(0x00a9b8ff),
        }
    }
    /// Only pairs of colours that Windows defines together, for high contrast.
    unsafe fn system() -> Self {
        let color = |index| COLORREF(GetSysColor(index));
        let (window, text, highlight) = (color(COLOR_WINDOW), color(COLOR_WINDOWTEXT), color(COLOR_HIGHLIGHT));
        Self {
            contrast: true,
            background: window,
            card: window,
            card_border: text,
            control: window,
            hover: window,
            pressed: window,
            border: text,
            text,
            note: text,
            disabled: color(COLOR_GRAYTEXT),
            accent: highlight,
            accent_hover: highlight,
            accent_pressed: highlight,
            on_accent: color(COLOR_HIGHLIGHTTEXT),
            warning: text,
        }
    }
}

pub(super) unsafe fn high_contrast() -> bool {
    // HIGHCONTRASTW.
    #[repr(C)]
    struct HighContrast { size: u32, flags: u32, scheme: *mut u16 }
    let mut value = HighContrast { size: std::mem::size_of::<HighContrast>() as u32, flags: 0, scheme: std::ptr::null_mut() };
    SystemParametersInfoW(SPI_GETHIGHCONTRAST, value.size, Some(&mut value as *mut _ as *mut _), SYSTEM_PARAMETERS_INFO_UPDATE_FLAGS(0)).is_ok()
        && value.flags & 1 != 0
}

// ---- The menu ----

/// What the open menu remembers. Fonts are replaced at the next layout and freed
/// with the window's owner.
pub(super) struct Menu {
    fonts: RefCell<Option<Fonts>>,
    icons: Cell<HFONT>,
    cards: RefCell<Vec<RECT>>,
    palette: Cell<Palette>,
    opened: Cell<Choices>,
    audio: Cell<Option<bool>>,
    ask: Cell<Option<bool>>,
    /// How many phones "Forget phones" removed while the menu was open.
    forgotten: Cell<usize>,
    from_gear: Cell<bool>,
    /// The control that had the keyboard when another window was activated.
    focus: Cell<HWND>,
    /// The user is dragging the menu, and it met another scale meanwhile.
    moving: Cell<bool>,
    rescaled: Cell<bool>,
}

impl Default for Menu {
    fn default() -> Self {
        Self {
            fonts: RefCell::new(None),
            icons: Cell::new(HFONT::default()),
            cards: RefCell::new(Vec::new()),
            palette: Cell::new(Palette::dark()),
            opened: Cell::new(Choices::of(&Settings::default())),
            audio: Cell::new(None),
            ask: Cell::new(None),
            forgotten: Cell::new(0),
            from_gear: Cell::new(false),
            focus: Cell::new(HWND::default()),
            moving: Cell::new(false),
            rescaled: Cell::new(false),
        }
    }
}

impl App {
    pub(super) unsafe fn open_settings(&self) {
        self.release(false);
        if !self.dialog.get().is_invalid() {
            let _ = SetForegroundWindow(self.dialog.get());
            return;
        }
        self.menu.from_gear.set(GetFocus() == self.gear.get());
        if let Err(error) = self.create_settings() {
            self.message(&format!("The settings could not be opened.\n\n{error}"));
            return;
        }
        let window = self.dialog.get();
        let _ = EnableWindow(self.parent.get(), false);
        let _ = ShowWindow(window, if self.preview { SW_SHOWNOACTIVATE } else { SW_SHOW });
        // Refresh the nonclient frame after the first show as well; the
        // inactive preview must receive the same dark caption treatment.
        self.settings_caption(window);
        let _ = SetWindowPos(window, None, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
        // Paint everything now, so the menu never builds up control by control.
        let _ = RedrawWindow(window, None, None, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW);
        if !self.preview {
            if let Ok(first) = GetDlgItem(window, QUALITY as i32) { let _ = SetFocus(first); }
        }
    }
    /// Make the complete menu, placed on the main window's monitor but not shown.
    unsafe fn create_settings(&self) -> windows::core::Result<()> {
        let instance = HINSTANCE(GetModuleHandleW(None)?.0);
        let mut parent = RECT::default();
        let _ = GetWindowRect(self.parent.get(), &mut parent);
        let work = work_area(self.parent.get());
        let (x, y) = inside((1, 1), parent, work);
        let window = CreateWindowExW(WS_EX_DLGMODALFRAME, CLASS, w!("ADAPT Wireless DeX settings"), STYLE,
            x, y, 1, 1, self.parent.get(), None, instance, Some(self as *const Self as *const _))?;
        // CreateWindow can apply its original size after WM_CREATE. Finalise
        // measured bounds only after it returns, before showing the window.
        self.settings_layout(window, parent, work);
        Ok(())
    }
    unsafe fn settings_caption(&self, window: HWND) {
        let dark = BOOL::from(!self.menu.palette.get().contrast);
        let _ = DwmSetWindowAttribute(window, DWMWA_USE_IMMERSIVE_DARK_MODE,
            &dark as *const _ as *const _, std::mem::size_of::<BOOL>() as u32);
    }
    unsafe fn settings_controls(&self, window: HWND) -> windows::core::Result<()> {
        self.preview_connection();
        self.menu.palette.set(Palette::current());
        self.menu.forgotten.set(0);
        self.menu.focus.set(HWND::default());
        self.menu.moving.set(false);
        self.menu.rescaled.set(false);
        self.menu.audio.set(audio_override(std::env::var(audio::ENV_VAR).ok().as_deref()));
        self.menu.ask.set(settings::ask_override(
            std::env::var_os("ADAPT_DEX_ASK").map(|value| value.to_string_lossy().into_owned()).as_deref()));
        self.settings_caption(window);
        let opened = Choices::of(&self.state.settings.lock().unwrap());
        self.menu.opened.set(opened);
        let instance = HINSTANCE(GetModuleHandleW(None)?.0);
        for (id, kind, _, text) in CONTROLS {
            let (class, style) = match kind {
                Kind::Label => (w!("STATIC"), 0),
                Kind::Plain => (w!("STATIC"), SS_NOPREFIX),
                Kind::PlainRight => (w!("STATIC"), SS_NOPREFIX | SS_RIGHT),
                Kind::List => (w!("COMBOBOX"), CBS_DROPDOWNLIST as u32 | CBS_OWNERDRAWFIXED as u32
                    | CBS_HASSTRINGS as u32 | WS_VSCROLL.0 | WS_TABSTOP.0),
                Kind::Slider => (TRACKBAR_CLASSW, WS_TABSTOP.0 | TBS_NOTICKS | TBS_FIXEDLENGTH),
                Kind::Check => (w!("BUTTON"), BS_AUTOCHECKBOX as u32 | WS_TABSTOP.0),
                Kind::Button => (w!("BUTTON"), BS_OWNERDRAW as u32 | WS_TABSTOP.0),
            };
            let text = wide(text);
            let control = CreateWindowExW(WINDOW_EX_STYLE(0), class, PCWSTR(text.as_ptr()),
                WS_CHILD | WS_VISIBLE | WINDOW_STYLE(style), 0, 0, 1, 1, window, HMENU(id as *mut _), instance, None)?;
            match kind {
                Kind::List => {
                    // Only the documented SetWindowTheme API is used. This optional theme
                    // name supplies a dark frame on Windows 11; owner drawing guarantees
                    // readable item colours even if that theme is absent.
                    if !self.menu.palette.get().contrast { let _ = SetWindowTheme(control, w!("DarkMode_CFD"), None); }
                    for (_, name) in QUALITIES {
                        let name = wide(name);
                        SendMessageW(control, CB_ADDSTRING, WPARAM(0), LPARAM(name.as_ptr() as isize));
                    }
                    let index = QUALITIES.iter().position(|(quality, _)| *quality == opened.quality).unwrap_or(0);
                    SendMessageW(control, CB_SETCURSEL, WPARAM(index), LPARAM(0));
                }
                Kind::Slider => {
                    SendMessageW(control, TBM_SETRANGE, WPARAM(1), LPARAM(30 | (120 << 16)));
                    SendMessageW(control, TBM_SETPOS, WPARAM(1), LPARAM(opened.scroll_speed as isize));
                    SendMessageW(control, TBM_SETLINESIZE, WPARAM(0), LPARAM(5));
                    SendMessageW(control, TBM_SETPAGESIZE, WPARAM(0), LPARAM(15));
                }
                Kind::Check => {
                    let (on, forced) = match id {
                        SOUND => (opened.audio, self.menu.audio.get()),
                        ASK => (opened.ask, self.menu.ask.get()),
                        _ => (opened.always_on_top, None),
                    };
                    SendMessageW(control, BM_SETCHECK, WPARAM(forced.unwrap_or(on) as usize), LPARAM(0));
                    if forced.is_some() { let _ = EnableWindow(control, false); }
                }
                _ => {}
            }
            if matches!(kind, Kind::List | Kind::Check | Kind::Button) {
                let _ = SetWindowSubclass(control, Some(control_proc), 1, self as *const Self as usize);
            }
        }
        self.settings_status(window);
        SetTimer(window, TIMER, 500, None);
        Ok(())
    }
    unsafe fn settings_dpi(&self, window: HWND) -> i32 {
        let preview = (cfg!(debug_assertions) && self.preview)
            .then(|| std::env::var("ADAPT_DEX_PREVIEW_DPI").ok()?.parse().ok())
            .flatten()
            .filter(|dpi| [96, 120, 144, 192].contains(dpi));
        preview.unwrap_or(GetDpiForWindow(window).max(96) as i32)
    }
    /// Size the menu for its monitor and place it over `over`, inside `work`.
    unsafe fn settings_layout(&self, window: HWND, over: RECT, work: RECT) {
        let mut frame = RECT::default();
        let _ = AdjustWindowRectExForDpi(&mut frame, STYLE, false, WS_EX_DLGMODALFRAME, GetDpiForWindow(window));
        let (frame_width, frame_height) = (frame.right - frame.left, frame.bottom - frame.top);
        let dc = GetDC(window);
        let (fonts, plan) = fit(dc, self.settings_dpi(window),
            (work.right - work.left - frame_width, work.bottom - work.top - frame_height));
        let _ = ReleaseDC(window, dc);
        for (id, place) in &plan.places {
            let Ok(control) = GetDlgItem(window, *id as i32) else { continue };
            let face = CONTROLS.iter().find(|control| control.0 == *id).map_or(Face::Body, |control| control.2);
            SendMessageW(control, WM_SETFONT, WPARAM(fonts.face(face).0 as usize), LPARAM(0));
            // A list's height includes the part that drops down.
            let drop = if *id == QUALITY { plan.row * (QUALITIES.len() as i32 + 1) } else { 0 };
            let _ = MoveWindow(control, place.left, place.top, place.right - place.left, place.bottom - place.top + drop, true);
            if *id == QUALITY {
                let border = 2 * GetSystemMetricsForDpi(SM_CYFIXEDFRAME, GetDpiForWindow(window));
                SendMessageW(control, CB_SETITEMHEIGHT, WPARAM(usize::MAX), LPARAM((plan.row - border) as isize));
                SendMessageW(control, CB_SETITEMHEIGHT, WPARAM(0), LPARAM(plan.row as isize));
            }
            if *id == SPEED {
                SendMessageW(control, TBM_SETTHUMBLENGTH, WPARAM(plan.thumb as usize), LPARAM(0));
            }
        }
        self.menu.icons.set(fonts.icons);
        *self.menu.cards.borrow_mut() = plan.cards;
        // The controls have their new fonts; now the old ones can go.
        let old = self.menu.fonts.replace(Some(fonts));
        drop(old);
        let size = (plan.width + frame_width, plan.height + frame_height);
        let (x, y) = inside(size, over, work);
        let _ = SetWindowPos(window, None, x, y, size.0, size.1, SWP_NOZORDER | SWP_NOACTIVATE);
        let _ = RedrawWindow(window, None, None, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN);
    }
    /// Lay out again where the menu is now, on the monitor that shows it.
    unsafe fn settings_relayout(&self, window: HWND) {
        let mut over = RECT::default();
        let _ = GetWindowRect(window, &mut over);
        self.settings_layout(window, over, work_area(window));
    }
    /// Bring every text and button up to date with the receiver and the choices.
    unsafe fn settings_status(&self, window: HWND) {
        let show = |id: usize, value: &str| {
            let Ok(control) = GetDlgItem(window, id as i32) else { return };
            // Writing the same text again would make it flicker.
            if window_text(control) != value {
                let value = wide(value);
                let _ = SetWindowTextW(control, PCWSTR(value.as_ptr()));
            }
        };
        let enable = |id: usize, on: bool| {
            let Ok(control) = GetDlgItem(window, id as i32) else { return };
            if IsWindowEnabled(control).as_bool() == on { return; }
            if !on && GetFocus() == control {
                // A disabled control cannot keep the keyboard.
                if let Ok(first) = GetDlgItem(window, QUALITY as i32) { let _ = SetFocus(first); }
            }
            let _ = EnableWindow(control, on);
        };
        let active = self.state.session_active.load(Ordering::Acquire);
        let ending = self.state.disconnect.load(Ordering::Acquire);
        let remembered = self.state.settings.lock().unwrap().allowed_phones.len();
        show(CONNECTION_INFO, &connection_text(self.mode(), self.fps.get(), active, ending));
        show(PHONES_INFO, &phones_text(remembered, self.menu.forgotten.get()));
        show(SPEED_VALUE, &speed_text(slider_value(window)));
        show(SOUND_NOTE, sound_note(self.menu.audio.get()));
        show(ASK_NOTE, ask_note(self.menu.ask.get(), checked(window, ASK)));
        enable(DISCONNECT, active && !ending);
        enable(FORGET, remembered > 0);
    }
    /// What the controls say now. A choice that was forced when the program was
    /// started is reported as it was, so the saved value survives.
    unsafe fn settings_choices(&self, window: HWND) -> Result<Choices> {
        let index = GetDlgItem(window, QUALITY as i32)
            .map_or(-1, |list| SendMessageW(list, CB_GETCURSEL, WPARAM(0), LPARAM(0)).0);
        let Some((quality, _)) = usize::try_from(index).ok().and_then(|index| QUALITIES.get(index)) else {
            anyhow::bail!("Choose a picture quality first.");
        };
        let opened = self.menu.opened.get();
        Ok(Choices {
            quality: *quality,
            scroll_speed: slider_value(window),
            always_on_top: checked(window, TOP),
            ask: if self.menu.ask.get().is_some() { opened.ask } else { checked(window, ASK) },
            audio: if self.menu.audio.get().is_some() { opened.audio } else { checked(window, SOUND) },
        })
    }
    unsafe fn save_settings(&self, window: HWND) {
        let opened = self.menu.opened.get();
        let result = self.settings_choices(window)
            .and_then(|choices| self.change_settings(Damaged::Replace, |settings| choices.write(&opened, settings)));
        if let Err(error) = result {
            self.state.log(format!("Could not save the settings: {error:#}"));
            self.message(&format!("Your settings were not saved. The menu stays open, so you can try again.\n\n{error:#}"));
            return;
        }
        let on_top = self.state.settings.lock().unwrap().always_on_top;
        if let Err(error) = SetWindowPos(self.parent.get(), if on_top { HWND_TOPMOST } else { HWND_NOTOPMOST },
            0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE) {
            self.state.log(format!("Could not change whether the window stays on top: {error}"));
        }
        self.close_settings();
    }
    /// Change and save settings in one step, so no other change can be lost.
    /// Only the window's thread changes them, and the lock is not held while
    /// the disk works: connecting and playing sound need these values too.
    pub(super) fn change_settings(&self, damaged: Damaged, change: impl FnOnce(&mut Settings)) -> Result<()> {
        let current = self.state.settings.lock().unwrap().clone();
        let changed = settings::update(&current, damaged, change)?;
        *self.state.settings.lock().unwrap() = changed;
        Ok(())
    }
    unsafe fn forget_phones(&self, window: HWND) {
        let (count, asks) = {
            let settings = self.state.settings.lock().unwrap();
            (settings.allowed_phones.len(), self.menu.ask.get().unwrap_or(settings.ask_before_connecting))
        };
        if count == 0 { return; }
        let question = wide(&forget_question(count, asks));
        let answer = MessageBoxW(window, PCWSTR(question.as_ptr()), w!("Forget phones"), MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2);
        // The menu can close behind the question when the receiver is stopped.
        if answer != IDYES || self.dialog.get() != window { return; }
        let mut forgotten = 0;
        match self.change_settings(Damaged::Replace, |settings| {
            forgotten = settings.allowed_phones.len();
            settings.allowed_phones.clear();
        }) {
            Ok(()) => self.menu.forgotten.set(forgotten),
            Err(error) => self.message(&format!("The phones were not forgotten.\n\n{error:#}")),
        }
        if self.dialog.get() == window { self.settings_status(window); }
    }
    unsafe fn open_log(&self, window: HWND) {
        let path = match settings::data_dir() {
            Ok(directory) => directory.join("DeXDesk.log"),
            Err(error) => return self.message(&format!("The log file could not be found.\n\n{error:#}")),
        };
        if !path.is_file() {
            return self.message(&format!("There is no log file yet. It belongs here:\n\n{}", path.display()));
        }
        let start = |file: &str, parameters: Option<&str>| {
            let (file, parameters) = (wide(file), parameters.map(wide));
            // Values above 32 mean that it worked.
            ShellExecuteW(window, w!("open"), PCWSTR(file.as_ptr()),
                parameters.as_ref().map_or(PCWSTR::null(), |text| PCWSTR(text.as_ptr())), None, SW_SHOWNORMAL).0 as isize > 32
        };
        let name = path.to_string_lossy();
        // Some computers have no program chosen for .log files.
        if !start(&name, None) && !start("notepad.exe", Some(&format!("\"{name}\""))) {
            self.message(&format!("Windows could not open the log file. You can find it here:\n\n{name}"));
        }
    }
    pub(super) unsafe fn close_settings(&self) {
        let window = self.dialog.replace(HWND::default());
        if window.is_invalid() { return; }
        let _ = EnableWindow(self.parent.get(), true);
        SetWindowLongPtrW(window, GWLP_USERDATA, 0);
        let _ = DestroyWindow(window);
        if !self.preview {
            let _ = SetForegroundWindow(self.parent.get());
            if self.menu.from_gear.get() && !self.closing.get() { let _ = SetFocus(self.gear.get()); }
        }
    }
    /// Keys that Windows does not handle by itself here. Returns whether the
    /// message was used up.
    pub(super) unsafe fn menu_key(&self, message: &MSG) -> bool {
        if message.message != WM_KEYDOWN { return false; }
        let key = VIRTUAL_KEY(message.wParam.0 as u16);
        let repeated = message.lParam.0 & (1 << 30) != 0;
        let dialog = self.dialog.get();
        if dialog.is_invalid() {
            return self.gear_key(message.hwnd, key, repeated);
        }
        if message.hwnd != dialog && !IsChild(dialog, message.hwnd).as_bool() { return false; }
        if key != VK_ESCAPE && key != VK_RETURN { return false; }
        let list = GetDlgItem(dialog, QUALITY as i32).unwrap_or_default();
        if SendMessageW(list, CB_GETDROPPEDSTATE, WPARAM(0), LPARAM(0)).0 != 0 { return false; }
        if !repeated {
            // Enter presses the button that has the keyboard; anywhere else it saves.
            let focused = GetDlgCtrlID(GetFocus()) as usize;
            let command = if key == VK_ESCAPE { CANCEL }
                else if [DISCONNECT, LOG, FORGET, CANCEL].contains(&focused) { focused } else { SAVE };
            SendMessageW(dialog, WM_COMMAND, WPARAM(command), LPARAM(0));
        }
        true
    }
    /// Tab reaches the settings button and Enter presses it, except while the
    /// keyboard belongs to the phone.
    unsafe fn gear_key(&self, window: HWND, key: VIRTUAL_KEY, repeated: bool) -> bool {
        let (parent, gear) = (self.parent.get(), self.gear.get());
        if self.hovered.get() || self.closing.get() || window != parent && !IsChild(parent, window).as_bool() { return false; }
        if key == VK_TAB && GetKeyState(VK_CONTROL.0 as i32) >= 0 {
            SendMessageW(parent, WM_CHANGEUISTATE, WPARAM((UIS_CLEAR | UISF_HIDEFOCUS << 16) as usize), LPARAM(0));
            let _ = SetFocus(if GetFocus() == gear { parent } else { gear });
            return true;
        }
        if key == VK_RETURN && window == gear {
            if !repeated { self.open_settings(); }
            return true;
        }
        false
    }
    /// Debug previews can show the menu as it looks while a phone is connected.
    fn preview_connection(&self) {
        if cfg!(debug_assertions) && self.preview && std::env::var_os("ADAPT_DEX_PREVIEW_CONNECTED").is_some() {
            *self.state.mode.lock().unwrap() = Some(VideoMode { width: 1920, height: 1080, fps: 60 });
            self.state.session_active.store(true, Ordering::Release);
            self.state.frames.fetch_add(29, Ordering::AcqRel);
        }
    }
}

unsafe fn window_text(window: HWND) -> String {
    let mut buffer = [0u16; 256];
    let count = GetWindowTextW(window, &mut buffer).max(0) as usize;
    String::from_utf16_lossy(&buffer[..count])
}
unsafe fn checked(window: HWND, id: usize) -> bool {
    GetDlgItem(window, id as i32).is_ok_and(|control|
        SendMessageW(control, BM_GETCHECK, WPARAM(0), LPARAM(0)).0 == BST_CHECKED.0 as isize)
}
unsafe fn slider_value(window: HWND) -> u32 {
    GetDlgItem(window, SPEED as i32).map_or(0, |slider| SendMessageW(slider, TBM_GETPOS, WPARAM(0), LPARAM(0)).0 as u32)
}

pub(super) unsafe extern "system" fn settings_proc(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let pointer = app_pointer(window, message, lparam);
    if pointer.is_null() {
        return DefWindowProcW(window, message, wparam, lparam);
    }
    let app = &*pointer;
    if message == WM_NCCREATE {
        app.dialog.set(window);
    }
    match message {
        WM_CREATE => match app.settings_controls(window) {
            Ok(()) => LRESULT(0),
            Err(error) => {
                app.state.log(format!("Could not create the settings menu: {error}"));
                LRESULT(-1)
            }
        },
        WM_DPICHANGED => {
            let rect = &*(lparam.0 as *const RECT);
            app.menu.rescaled.set(true);
            // While it is dragged the pointer decides where the menu is; it is
            // brought fully onto the screen when it is let go.
            let work = if app.menu.moving.get() {
                RECT { left: i32::MIN / 4, top: i32::MIN / 4, right: i32::MAX / 4, bottom: i32::MAX / 4 }
            } else { work_area(window) };
            app.settings_layout(window, *rect, work);
            LRESULT(0)
        }
        WM_ENTERSIZEMOVE => { app.menu.moving.set(true); app.menu.rescaled.set(false); LRESULT(0) }
        WM_EXITSIZEMOVE => {
            app.menu.moving.set(false);
            if app.menu.rescaled.replace(false) { app.settings_relayout(window); }
            LRESULT(0)
        }
        WM_DISPLAYCHANGE => { app.settings_relayout(window); LRESULT(0) }
        WM_SETTINGCHANGE | WM_SYSCOLORCHANGE | WM_THEMECHANGED => {
            app.menu.palette.set(Palette::current());
            app.settings_caption(window);
            if message == WM_SETTINGCHANGE && wparam.0 == SPI_SETWORKAREA.0 as usize { app.settings_relayout(window); }
            let _ = RedrawWindow(window, None, None, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN);
            DefWindowProcW(window, message, wparam, lparam)
        }
        WM_TIMER => { app.preview_connection(); app.settings_status(window); LRESULT(0) }
        WM_HSCROLL => { app.settings_status(window); LRESULT(0) }
        WM_ERASEBKGND => {
            let palette = app.menu.palette.get();
            let dc = HDC(wparam.0 as *mut _);
            let mut rect = RECT::default();
            let _ = GetClientRect(window, &mut rect);
            fill(dc, &rect, palette.background);
            let radius = app.settings_dpi(window) * 10 / 96;
            for card in app.menu.cards.borrow().iter() {
                rounded(dc, card, radius, palette.card, palette.card_border);
            }
            LRESULT(1)
        }
        WM_CTLCOLORSTATIC | WM_CTLCOLORBTN | WM_CTLCOLORLISTBOX => {
            let palette = app.menu.palette.get();
            let dc = HDC(wparam.0 as *mut _);
            let id = GetDlgCtrlID(HWND(lparam.0 as *mut _)) as usize;
            let back = if message == WM_CTLCOLORLISTBOX { palette.control }
                else if [SAVE_NOTE, SAVE, CANCEL].contains(&id) { palette.background } else { palette.card };
            let small = CONTROLS.iter().any(|control| control.0 == id && control.2 == Face::Small);
            SetBkColor(dc, back);
            SetDCBrushColor(dc, back);
            SetTextColor(dc, if small { palette.note } else { palette.text });
            LRESULT(GetStockObject(DC_BRUSH).0 as isize)
        }
        WM_DRAWITEM => {
            draw_item(app, &*(lparam.0 as *const DRAWITEMSTRUCT));
            LRESULT(1)
        }
        WM_NOTIFY => {
            let header = &*(lparam.0 as *const NMHDR);
            if header.idFrom == SPEED && header.code == NM_CUSTOMDRAW {
                return draw_slider(&*(lparam.0 as *const NMCUSTOMDRAW), &app.menu.palette.get());
            }
            LRESULT(0)
        }
        WM_NEXTDLGCTL => {
            let next = if lparam.0 != 0 { HWND(wparam.0 as *mut _) } else {
                GetNextDlgTabItem(window, GetFocus(), wparam.0 != 0).unwrap_or_default()
            };
            let _ = SetFocus(next);
            LRESULT(0)
        }
        WM_SETFOCUS => {
            // Give the keyboard back to a control when Windows returns to the menu.
            let last = app.menu.focus.get();
            if IsChild(window, last).as_bool() && IsWindowEnabled(last).as_bool() {
                let _ = SetFocus(last);
            } else if let Ok(first) = GetDlgItem(window, QUALITY as i32) {
                let _ = SetFocus(first);
            }
            LRESULT(0)
        }
        WM_ACTIVATE if wparam.0 & 0xffff == WA_INACTIVE as usize => {
            app.menu.focus.set(GetFocus());
            LRESULT(0)
        }
        DM_GETDEFID => LRESULT(((DC_HASDEFID as usize) << 16 | SAVE) as isize),
        // The high word is 0 for a click. A double click also reports itself
        // separately, which must not press the button twice.
        WM_COMMAND if (wparam.0 >> 16) & 0xffff == 0 => {
            match wparam.0 & 0xffff {
                SAVE => app.save_settings(window),
                id if id == IDOK.0 as usize => app.save_settings(window),
                CANCEL => app.close_settings(),
                id if id == IDCANCEL.0 as usize => app.close_settings(),
                LOG => app.open_log(window),
                FORGET => app.forget_phones(window),
                DISCONNECT => {
                    // The menu stays open: it may hold choices that are not saved yet.
                    if app.state.session_active.load(Ordering::Acquire) {
                        app.state.disconnect.store(true, Ordering::Release);
                    }
                    app.settings_status(window);
                }
                ASK => app.settings_status(window),
                _ => {}
            }
            LRESULT(0)
        }
        WM_CLOSE => {
            app.close_settings();
            LRESULT(0)
        }
        _ => DefWindowProcW(window, message, wparam, lparam),
    }
}

// ---- Drawing: stock DC objects only, so nothing is allocated per paint ----

pub(super) unsafe fn fill(dc: HDC, rect: &RECT, color: COLORREF) {
    SetDCBrushColor(dc, color);
    FillRect(dc, rect, HBRUSH(GetStockObject(DC_BRUSH).0));
}
unsafe fn rounded(dc: HDC, rect: &RECT, radius: i32, inside: COLORREF, border: COLORREF) {
    let brush = SelectObject(dc, GetStockObject(DC_BRUSH));
    let pen = SelectObject(dc, GetStockObject(DC_PEN));
    SetDCBrushColor(dc, inside);
    SetDCPenColor(dc, border);
    let _ = RoundRect(dc, rect.left, rect.top, rect.right, rect.bottom, radius, radius);
    SelectObject(dc, pen);
    SelectObject(dc, brush);
}
/// An outline `width` pixels thick that leaves the inside alone.
unsafe fn ring(dc: HDC, rect: &RECT, radius: i32, width: i32, color: COLORREF) {
    let brush = SelectObject(dc, GetStockObject(NULL_BRUSH));
    let pen = SelectObject(dc, GetStockObject(DC_PEN));
    SetDCPenColor(dc, color);
    for inset in 0..width {
        let radius = (radius - inset).max(0);
        let _ = RoundRect(dc, rect.left + inset, rect.top + inset, rect.right - inset, rect.bottom - inset, radius, radius);
    }
    SelectObject(dc, pen);
    SelectObject(dc, brush);
}
unsafe fn measured(dc: HDC, font: HFONT, value: &str, width: i32) -> RECT {
    // DrawTextW reads what an empty text points to.
    if value.is_empty() { return RECT::default(); }
    let previous = SelectObject(dc, font);
    let mut rect = RECT { right: width, ..Default::default() };
    let mut value: Vec<u16> = value.encode_utf16().collect();
    DrawTextW(dc, &mut value, &mut rect, DT_CALCRECT | DT_WORDBREAK);
    SelectObject(dc, previous);
    rect
}
unsafe fn control_font(window: HWND) -> HFONT {
    HFONT(SendMessageW(window, WM_GETFONT, WPARAM(0), LPARAM(0)).0 as *mut _)
}
unsafe fn line_height(dc: HDC, font: HFONT) -> i32 {
    measured(dc, font, "Ag", 10_000).bottom.max(8)
}
/// Whether the pointer is over this control, and not over something in front of it.
unsafe fn pointed_at(window: HWND) -> bool {
    let mut cursor = POINT::default();
    GetCursorPos(&mut cursor).is_ok() && WindowFromPoint(cursor) == window
}

/// Paints the list and the check boxes, and follows the pointer for all of them.
unsafe extern "system" fn control_proc(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, _id: usize, data: usize) -> LRESULT {
    let id = GetDlgCtrlID(window) as usize;
    let painted = [QUALITY, SOUND, ASK, TOP].contains(&id);
    match message {
        WM_PAINT if painted => {
            let app = &*(data as *const App);
            let mut paint = PAINTSTRUCT::default();
            let dc = BeginPaint(window, &mut paint);
            SetBkMode(dc, TRANSPARENT);
            if id == QUALITY { draw_list(app, window, dc) } else { draw_check(app, window, dc) }
            let _ = EndPaint(window, &paint);
            return LRESULT(0);
        }
        WM_ERASEBKGND if painted => return LRESULT(1),
        WM_MOUSEMOVE => {
            let mut tracking = TRACKMOUSEEVENT { cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
                dwFlags: TME_QUERY, ..Default::default() };
            let _ = TrackMouseEvent(&mut tracking);
            if tracking.dwFlags & TME_LEAVE != TME_LEAVE || tracking.hwndTrack != window {
                tracking = TRACKMOUSEEVENT { cbSize: tracking.cbSize, dwFlags: TME_LEAVE, hwndTrack: window, ..Default::default() };
                let _ = TrackMouseEvent(&mut tracking);
                let _ = InvalidateRect(window, None, false);
            }
        }
        // Windows may draw its own look for these at once; draw ours over it.
        WM_MOUSELEAVE | WM_SETFOCUS | WM_KILLFOCUS | WM_ENABLE | WM_UPDATEUISTATE | BM_SETSTATE | BM_SETCHECK | CB_SETCURSEL => {
            let result = DefSubclassProc(window, message, wparam, lparam);
            let _ = InvalidateRect(window, None, false);
            return result;
        }
        WM_NCDESTROY => { let _ = RemoveWindowSubclass(window, Some(control_proc), 1); }
        // Dialog navigation may try to change an owner-drawn button's type.
        BM_SETSTYLE => return LRESULT(0),
        _ => {}
    }
    DefSubclassProc(window, message, wparam, lparam)
}

unsafe fn draw_list(app: &App, window: HWND, dc: HDC) {
    let palette = app.menu.palette.get();
    let s = app.settings_dpi(window);
    let mut rect = RECT::default();
    let _ = GetClientRect(window, &mut rect);
    let font = control_font(window);
    let line = line_height(dc, font);
    let open = SendMessageW(window, CB_GETDROPPEDSTATE, WPARAM(0), LPARAM(0)).0 != 0;
    let focused = GetFocus() == window || open;
    let hot = pointed_at(window);
    fill(dc, &rect, palette.card);
    rounded(dc, &rect, s * 6 / 96, if hot && !open { palette.hover } else { palette.control },
        if hot { palette.note } else { palette.border });
    if focused { ring(dc, &rect, s * 6 / 96, (s / 48).max(2), palette.accent); }
    let index = SendMessageW(window, CB_GETCURSEL, WPARAM(0), LPARAM(0)).0;
    let name = usize::try_from(index).ok().and_then(|index| QUALITIES.get(index)).map_or("", |(_, name)| name);
    let arrow = RECT { left: rect.right - line - line / 2, ..rect };
    text(dc, font, palette.text, name, RECT { left: rect.left + line / 2, right: arrow.left, ..rect },
        DT_LEFT | DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS);
    text(dc, app.menu.icons.get(), palette.text, CHEVRON, arrow, DT_CENTER | DT_SINGLELINE | DT_VCENTER);
}

unsafe fn draw_check(app: &App, window: HWND, dc: HDC) {
    let palette = app.menu.palette.get();
    let s = app.settings_dpi(window);
    let mut rect = RECT::default();
    let _ = GetClientRect(window, &mut rect);
    fill(dc, &rect, palette.card);
    let font = control_font(window);
    let size = line_height(dc, font);
    let state = SendMessageW(window, BM_GETSTATE, WPARAM(0), LPARAM(0)).0 as u32;
    let (on, pressed) = (state & BST_CHECKED.0 != 0, state & BST_PUSHED != 0);
    let disabled = !IsWindowEnabled(window).as_bool();
    let hot = !disabled && pointed_at(window);
    let inset = (s * 3 / 96).max(2);
    let mark = RECT { left: inset, top: (rect.bottom - size) / 2, right: inset + size, bottom: (rect.bottom - size) / 2 + size };
    let (inside, border) = if disabled { (if on { palette.disabled } else { palette.card }, palette.disabled) }
        else if on { (if pressed { palette.accent_pressed } else if hot { palette.accent_hover } else { palette.accent }, palette.accent) }
        else { (if pressed { palette.pressed } else if hot { palette.hover } else { palette.control }, if hot { palette.accent } else { palette.note }) };
    rounded(dc, &mark, s * 5 / 96, inside, border);
    if on {
        text(dc, app.menu.icons.get(), if disabled { palette.card } else { palette.on_accent }, CHECK, mark, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
    }
    let name = RECT { left: mark.right + size / 2, ..rect };
    text(dc, font, if disabled { palette.disabled } else { palette.text }, &window_text(window), name, DT_LEFT | DT_VCENTER | DT_SINGLELINE);
    if GetFocus() == window {
        let end = name.left + measured(dc, font, &window_text(window), 10_000).right + size / 2;
        ring(dc, &RECT { right: end.min(rect.right), ..rect }, s * 6 / 96, (s / 48).max(2), palette.accent);
    }
}

unsafe fn draw_item(app: &App, draw: &DRAWITEMSTRUCT) {
    let palette = app.menu.palette.get();
    let id = draw.CtlID as usize;
    let s = app.settings_dpi(app.dialog.get());
    let (dc, rect, font) = (draw.hDC, draw.rcItem, control_font(draw.hwndItem));
    let selected = draw.itemState.0 & ODS_SELECTED.0 != 0;
    SetBkMode(dc, TRANSPARENT);
    if id == QUALITY {
        if draw.itemState.0 & ODS_COMBOBOXEDIT.0 != 0 {
            // The closed list paints itself.
            let _ = InvalidateRect(draw.hwndItem, None, false);
            return;
        }
        let (back, front) = if !selected { (palette.control, palette.text) }
            else if palette.contrast { (palette.accent, palette.on_accent) } else { (palette.pressed, palette.text) };
        fill(dc, &rect, back);
        if selected && !palette.contrast {
            fill(dc, &RECT { right: rect.left + (s * 3 / 96).max(3), ..rect }, palette.accent);
        }
        let name = QUALITIES.get(draw.itemID as usize).map_or("", |(_, name)| name);
        text(dc, font, front, name, RECT { left: rect.left + line_height(dc, font) / 2, ..rect }, DT_LEFT | DT_VCENTER | DT_SINGLELINE);
        return;
    }
    let disabled = draw.itemState.0 & ODS_DISABLED.0 != 0;
    let hot = !disabled && pointed_at(draw.hwndItem);
    let primary = id == SAVE;
    fill(dc, &rect, if primary || id == CANCEL { palette.background } else { palette.card });
    let back = match (primary, disabled) {
        (_, true) => palette.card,
        (true, _) => if selected { palette.accent_pressed } else if hot { palette.accent_hover } else { palette.accent },
        _ => if selected { palette.pressed } else if hot { palette.hover } else { palette.control },
    };
    let border = if disabled { palette.card_border } else if primary || hot && palette.contrast { palette.accent } else { palette.border };
    rounded(dc, &rect, s * 6 / 96, back, border);
    let color = if disabled { palette.disabled } else if primary { palette.on_accent }
        else if id == DISCONNECT { palette.warning } else { palette.text };
    text(dc, font, color, &window_text(draw.hwndItem), rect, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
    if draw.itemState.0 & ODS_FOCUS.0 != 0 {
        let width = (s / 48).max(2);
        if primary {
            // On the light button the outline needs a gap in the other colour.
            ring(dc, &rect, s * 6 / 96, width, palette.text);
            let gap = RECT { left: rect.left + width, top: rect.top + width, right: rect.right - width, bottom: rect.bottom - width };
            ring(dc, &gap, s * 4 / 96, width, palette.on_accent);
        } else {
            ring(dc, &rect, s * 6 / 96, width, palette.accent);
        }
    }
}

unsafe fn draw_slider(draw: &NMCUSTOMDRAW, palette: &Palette) -> LRESULT {
    let window = draw.hdr.hwndFrom;
    if draw.dwDrawStage == CDDS_PREPAINT {
        return LRESULT((CDRF_NOTIFYITEMDRAW | CDRF_NOTIFYPOSTPAINT) as isize);
    }
    if draw.dwDrawStage == CDDS_POSTPAINT && GetFocus() == window {
        let mut rect = RECT::default();
        let _ = GetClientRect(window, &mut rect);
        // Square, to cover the dotted outline that Windows drew.
        ring(draw.hdc, &rect, 0, (GetDpiForWindow(window) as i32 / 48).max(2), palette.accent);
    }
    if draw.dwDrawStage == CDDS_ITEMPREPAINT {
        match draw.dwItemSpec as u32 {
            TBCD_CHANNEL => {
                let mut thumb = RECT::default();
                SendMessageW(window, TBM_GETTHUMBRECT, WPARAM(0), LPARAM(&mut thumb as *mut _ as isize));
                fill(draw.hdc, &draw.rc, palette.border);
                fill(draw.hdc, &RECT { right: thumb.left.max(draw.rc.left), ..draw.rc }, palette.accent);
                return LRESULT(CDRF_SKIPDEFAULT as isize);
            }
            // The native control keeps its pointer and keyboard behaviour.
            TBCD_THUMB => {
                let color = if draw.uItemState.0 & CDIS_DISABLED.0 != 0 { palette.disabled }
                    else if draw.uItemState.0 & (CDIS_SELECTED.0 | CDIS_HOT.0) != 0 { palette.text } else { palette.accent };
                rounded(draw.hdc, &draw.rc, draw.rc.right - draw.rc.left, color, color);
                return LRESULT(CDRF_SKIPDEFAULT as isize);
            }
            _ => {}
        }
    }
    LRESULT(CDRF_DODEFAULT as isize)
}

// ---- The settings button on the main window ----

/// The outline that marks the keyboard stays hidden until Tab is used.
pub(super) unsafe fn prepare_gear(gear: HWND) {
    let _ = SetWindowSubclass(gear, Some(control_proc), 1, 0);
    SendMessageW(gear, WM_CHANGEUISTATE, WPARAM((UIS_SET | UISF_HIDEFOCUS << 16) as usize), LPARAM(0));
}

/// `behind` paints what lies under the button and returns whether it did.
pub(super) unsafe fn draw_gear(draw: &DRAWITEMSTRUCT, icons: HFONT, behind: impl Fn(HDC, RECT) -> bool) {
    let palette = Palette::current();
    let (dc, rect) = (draw.hDC, draw.rcItem);
    let s = GetDpiForWindow(draw.hwndItem) as i32;
    let has = |state: ODS_FLAGS| draw.itemState.0 & state.0 != 0;
    let (pressed, hot) = (has(ODS_SELECTED), pointed_at(draw.hwndItem));
    if palette.contrast || !behind(dc, rect) { fill(dc, &rect, palette.background); }
    if (pressed || hot) && !has(ODS_DISABLED) {
        rounded(dc, &rect, s * 8 / 96, if pressed { palette.pressed } else { palette.control },
            if palette.contrast { palette.accent } else { palette.border });
    }
    if has(ODS_FOCUS) && !has(ODS_NOFOCUSRECT) {
        ring(dc, &rect, s * 8 / 96, (s / 48).max(2), palette.accent);
    }
    SetBkMode(dc, TRANSPARENT);
    text(dc, icons, if has(ODS_DISABLED) { palette.disabled } else { palette.text }, "\u{e713}", rect, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::System::Threading::{GetCurrentProcess, GetGuiResources, GR_GDIOBJECTS, GR_USEROBJECTS};

    /// Usable client size on a monitor with a one-line taskbar and a caption.
    fn client(width: i32, height: i32, dpi: i32) -> (i32, i32) {
        (width - 16 * dpi / 96, height - (48 + 40) * dpi / 96)
    }

    unsafe fn with_plan(dpi: i32, available: (i32, i32), check: impl Fn(HDC, &Fonts, &Plan)) {
        let dc = CreateCompatibleDC(None);
        let (fonts, plan) = fit(dc, dpi, available);
        check(dc, &fonts, &plan);
        drop(fonts);
        let _ = DeleteDC(dc);
    }

    fn overlap(a: &RECT, b: &RECT) -> bool {
        a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom
    }

    #[test]
    fn the_menu_fits_small_and_scaled_screens_without_overlap() {
        for (width, height) in [(1366, 768), (1920, 1080), (2560, 1440)] {
            for dpi in [96, 120, 144, 192] {
                let room = client(width, height, dpi);
                unsafe { with_plan(dpi, room, |_, _, plan| {
                    assert!(plan.width <= room.0 && plan.height <= room.1, "{width}x{height} at {dpi}: {}x{}", plan.width, plan.height);
                    assert_eq!(plan.places.len(), CONTROLS.len());
                    assert_eq!(plan.cards.len(), 6);
                    for (index, (id, place)) in plan.places.iter().enumerate() {
                        assert!(place.left >= 0 && place.top >= 0 && place.right <= plan.width && place.bottom <= plan.height, "{id}");
                        assert!(place.right > place.left && place.bottom > place.top, "{id}");
                        for (other, second) in &plan.places[index + 1..] {
                            assert!(!overlap(place, second), "{id} over {other} at {dpi}");
                        }
                        let inside = plan.cards.iter().any(|card| place.left >= card.left && place.right <= card.right
                            && place.top >= card.top && place.bottom <= card.bottom);
                        assert_eq!(inside, ![SAVE_NOTE, CANCEL, SAVE].contains(id), "{id}");
                    }
                }); }
            }
        }
    }

    #[test]
    fn the_named_screens_need_no_smaller_text() {
        for (width, height, dpi) in [(1366, 768, 96), (1366, 768, 120), (1920, 1080, 120), (1920, 1080, 144)] {
            let room = client(width, height, dpi);
            unsafe {
                let dc = CreateCompatibleDC(None);
                let fonts = Fonts::new(dpi);
                let plan = plan(dpi, false, &|face, text, width| {
                    let rect = measured(dc, fonts.face(face), text, width);
                    (rect.right, rect.bottom)
                });
                drop(fonts);
                let _ = DeleteDC(dc);
                assert!(plan.width <= room.0 && plan.height <= room.1, "{width}x{height} at {dpi}: {}x{} in {room:?}", plan.width, plan.height);
            }
        }
    }

    #[test]
    fn every_text_fits_its_place() {
        let mut texts: Vec<(usize, String)> = CONTROLS.iter().map(|control| (control.0, control.3.to_owned())).collect();
        for forced in [None, Some(true), Some(false)] {
            texts.push((SOUND_NOTE, sound_note(forced).into()));
            for asks in [true, false] { texts.push((ASK_NOTE, ask_note(forced, asks).into())); }
        }
        for (remembered, forgotten) in [(0, 0), (1, 0), (32, 0), (0, 1), (0, 32)] {
            texts.push((PHONES_INFO, phones_text(remembered, forgotten)));
        }
        for speed in [30, 60, 120] { texts.push((SPEED_VALUE, speed_text(speed))); }
        let mode = Some(VideoMode { width: 1920, height: 1080, fps: 60 });
        for (mode, active, ending) in [(None, false, false), (None, true, false), (mode, true, false), (mode, true, true)] {
            texts.push((CONNECTION_INFO, connection_text(mode, 120.0, active, ending)));
        }
        for dpi in [96, 120, 144, 192] {
            unsafe { with_plan(dpi, (10_000, 10_000), |dc, fonts, plan| {
                for (id, text) in &texts {
                    let place = plan.places.iter().find(|place| place.0 == *id).unwrap().1;
                    let (_, kind, face, _) = CONTROLS.into_iter().find(|control| control.0 == *id).unwrap();
                    let around = if kind == Kind::Check { (place.bottom - place.top) * 3 / 2 } else { 0 };
                    let size = measured(dc, fonts.face(face), text, place.right - place.left - around);
                    assert!(size.right <= place.right - place.left - around && size.bottom <= place.bottom - place.top,
                        "{text:?} at {dpi}: {}x{} in {place:?}", size.right, size.bottom);
                }
            }); }
        }
    }

    #[test]
    fn alt_letters_are_unique_and_every_control_has_one() {
        let mut letters = BTreeSet::new();
        for (index, (id, kind, _, text)) in CONTROLS.into_iter().enumerate() {
            let letter = text.split_once('&').and_then(|(_, rest)| rest.chars().next()).map(|c| c.to_ascii_lowercase());
            match kind {
                // Named, and reached, through the label directly before it.
                Kind::List | Kind::Slider => assert_eq!(CONTROLS[index - 1].1, Kind::Label, "{id}"),
                Kind::Plain | Kind::PlainRight => assert_eq!(letter, None, "{id}"),
                Kind::Label | Kind::Check | Kind::Button => {
                    assert!(letters.insert(letter.expect("an Alt letter")), "{text} repeats a letter");
                }
            }
        }
    }

    #[test]
    fn the_menu_opens_inside_the_work_area() {
        let work = RECT { left: -1366, top: 40, right: 0, bottom: 768 };
        for over in [
            RECT { left: -1000, top: 200, right: -300, bottom: 600 },
            RECT { left: -2000, top: -500, right: -1300, bottom: 10 },
            RECT { left: -100, top: 700, right: 900, bottom: 1400 },
        ] {
            let (x, y) = inside((900, 600), over, work);
            assert!(x >= work.left && x + 900 <= work.right && y >= work.top && y + 600 <= work.bottom, "{over:?}");
        }
        assert_eq!(inside((100, 100), RECT { left: 0, top: 0, right: 300, bottom: 300 }, RECT { left: 0, top: 0, right: 900, bottom: 900 }), (100, 100));
        // Larger than the screen: the top left corner, with the title, stays visible.
        assert_eq!(inside((2000, 2000), work, work), (work.left, work.top));
    }

    #[test]
    fn saving_writes_only_what_was_changed_in_the_menu() {
        let opened = Choices::of(&Settings::default());
        let mut settings = Settings { quality: Quality::Hd60, always_on_top: true, ..Settings::default() };
        settings.remember("a");
        Choices { scroll_speed: 90, audio: true, ..opened }.write(&opened, &mut settings);
        assert!(settings.scroll_speed == 90 && settings.audio);
        assert!(settings.quality == Quality::Hd60 && settings.always_on_top && settings.remembers("a"));
        Choices { quality: Quality::FullHd30, ask: false, always_on_top: true, ..opened }.write(&opened, &mut settings);
        assert!(settings.quality == Quality::FullHd30 && !settings.ask_before_connecting && settings.always_on_top);
    }

    #[test]
    fn an_override_is_recognised_exactly_when_it_decides() {
        for (value, forced) in [(None, None), (Some(""), None), (Some("maybe"), None),
            (Some("1"), Some(true)), (Some(" ON "), Some(true)), (Some("0"), Some(false)), (Some("off"), Some(false))] {
            assert_eq!(audio_override(value), forced, "{value:?}");
        }
        assert!(sound_note(None).contains("next time") && sound_note(None).contains("Experimental"));
        assert!(sound_note(Some(true)).starts_with("Turned on") && sound_note(Some(false)).starts_with("Turned off"));
        assert!(ask_note(Some(false), true).starts_with("Turned off"));
        assert_ne!(ask_note(None, true), ask_note(None, false));
    }

    #[test]
    fn the_connection_text_keeps_every_fact() {
        let mode = Some(VideoMode { width: 1920, height: 1080, fps: 60 });
        let text = connection_text(mode, 59.94, true, false);
        for part in ["1920 x 1080", "60 FPS selected", "59.9 FPS"] { assert!(text.contains(part), "{text}"); }
        assert_eq!(connection_text(None, 0.0, false, false), "Not connected");
        // A disconnect request left over after the phone has gone is not shown.
        assert_eq!(connection_text(None, 0.0, false, true), "Not connected");
        assert_eq!(connection_text(None, 0.0, true, false), "A phone is connecting...");
        assert_eq!(connection_text(mode, 60.0, true, true), "Disconnecting...");
    }

    #[test]
    fn counts_of_phones_read_naturally() {
        assert_eq!(phones_text(0, 0), "No phones remembered");
        assert!(phones_text(1, 0).starts_with("1 phone remembered") && phones_text(3, 0).starts_with("3 phones remembered"));
        assert_eq!(phones_text(0, 1), "Done, 1 phone forgotten");
        assert!(phones_text(2, 3).starts_with("2 phones remembered"), "remembered again after forgetting");
        assert!(forget_question(1, true).starts_with("Forget 1 phone ") && forget_question(2, true).contains("asked again"));
        assert!(!forget_question(2, false).contains("asked again"));
    }

    /// The real window, never shown: opened and closed often it must give back
    /// every GDI and window handle, and its controls must work together.
    #[test]
    fn the_window_is_complete_and_releases_every_handle() {
        unsafe extern "system" fn plain(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
            DefWindowProcW(window, message, wparam, lparam)
        }
        unsafe {
            let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-menu", std::process::id()));
            let mut stored = Settings { scroll_speed: 75, audio: true, ..Settings::default() };
            stored.remember("a");
            let state = AppState::in_directory(stored, directory.clone(), false).unwrap();
            let instance = HINSTANCE(GetModuleHandleW(None).unwrap().0);
            let common = INITCOMMONCONTROLSEX { dwSize: std::mem::size_of::<INITCOMMONCONTROLSEX>() as u32, dwICC: ICC_BAR_CLASSES };
            assert!(InitCommonControlsEx(&common).as_bool());
            let owner = w!("dexdesk test owner");
            let procedures: [(PCWSTR, WNDPROC); 2] = [(CLASS, Some(settings_proc)), (owner, Some(plain))];
            for (name, procedure) in procedures {
                assert_ne!(RegisterClassW(&WNDCLASSW { lpfnWndProc: procedure, hInstance: instance, lpszClassName: name, ..Default::default() }), 0);
            }
            let app = Box::new(App::new(state.clone(), false, true));
            app.parent.set(CreateWindowExW(WINDOW_EX_STYLE(0), owner, None, WS_OVERLAPPEDWINDOW, 0, 0, 640, 480, None, None, instance, None).unwrap());

            app.create_settings().unwrap();
            let window = app.dialog.get();
            let opened = app.settings_choices(window).unwrap();
            assert_eq!(opened, app.menu.opened.get(), "opening and saving changes nothing");
            assert_eq!(window_text(GetDlgItem(window, SPEED_VALUE as i32).unwrap()), "Faster (75)");
            assert!(window_text(GetDlgItem(window, PHONES_INFO as i32).unwrap()).starts_with("1 phone remembered"));

            // Tab visits the enabled controls in reading order.
            let mut order = Vec::new();
            let mut next = GetDlgItem(window, QUALITY as i32).unwrap();
            loop {
                order.push(GetDlgCtrlID(next) as usize);
                next = GetNextDlgTabItem(window, next, false).unwrap();
                if GetDlgCtrlID(next) as usize == QUALITY || order.len() > 20 { break; }
            }
            assert_eq!(order, [QUALITY, SPEED, SOUND, LOG, ASK, FORGET, TOP, CANCEL, SAVE], "Disconnect waits for a phone");

            // The open menu follows the connection.
            *state.mode.lock().unwrap() = Some(VideoMode { width: 1280, height: 720, fps: 60 });
            state.session_active.store(true, Ordering::Release);
            SendMessageW(window, WM_TIMER, WPARAM(TIMER), LPARAM(0));
            assert!(window_text(GetDlgItem(window, CONNECTION_INFO as i32).unwrap()).contains("1280 x 720"));
            assert!(IsWindowEnabled(GetDlgItem(window, DISCONNECT as i32).unwrap()).as_bool());
            // A double click's second report does nothing; a click disconnects and keeps the menu.
            SendMessageW(window, WM_COMMAND, WPARAM(DISCONNECT | (BN_DOUBLECLICKED as usize) << 16), LPARAM(0));
            assert!(!state.disconnect.load(Ordering::Acquire));
            SendMessageW(window, WM_COMMAND, WPARAM(DISCONNECT), LPARAM(0));
            assert!(state.disconnect.load(Ordering::Acquire) && app.dialog.get() == window);
            assert!(!IsWindowEnabled(GetDlgItem(window, DISCONNECT as i32).unwrap()).as_bool());
            app.close_settings();
            assert!(app.dialog.get().is_invalid());

            let handles = |kind| GetGuiResources(GetCurrentProcess(), kind);
            let cycle = || {
                app.create_settings().unwrap();
                let window = app.dialog.get();
                // Draw everything into a memory bitmap too.
                let dc = GetDC(None);
                let memory = CreateCompatibleDC(dc);
                let bitmap = CreateCompatibleBitmap(dc, 1200, 900);
                let old = SelectObject(memory, bitmap);
                SendMessageW(window, WM_ERASEBKGND, WPARAM(memory.0 as usize), LPARAM(0));
                draw_list(&app, GetDlgItem(window, QUALITY as i32).unwrap(), memory);
                draw_check(&app, GetDlgItem(window, SOUND as i32).unwrap(), memory);
                draw_item(&app, &DRAWITEMSTRUCT { CtlID: SAVE as u32, itemState: ODS_FOCUS, hDC: memory,
                    hwndItem: GetDlgItem(window, SAVE as i32).unwrap(), rcItem: RECT { left: 0, top: 0, right: 90, bottom: 30 }, ..Default::default() });
                SelectObject(memory, old);
                let _ = DeleteObject(bitmap);
                let _ = DeleteDC(memory);
                let _ = ReleaseDC(None, dc);
                app.settings_relayout(window);
                app.close_settings();
            };
            for _ in 0..5 { cycle(); }
            let before = (handles(GR_GDIOBJECTS), handles(GR_USEROBJECTS));
            for _ in 0..40 { cycle(); }
            let after = (handles(GR_GDIOBJECTS), handles(GR_USEROBJECTS));
            // Other tests share the process, so allow a few of their handles.
            assert!(after.0 <= before.0 + 15 && after.1 <= before.1 + 15, "handles grew from {before:?} to {after:?}");
            drop(app);
            drop(state);
            let _ = std::fs::remove_dir_all(&directory);
        }
    }
}

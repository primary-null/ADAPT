use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use std::{ffi::OsString, fs, path::{Path, PathBuf}};

/// File names inside the data directory. They are part of the contract with
/// the ADAPT CLI (see the README).
pub const STATUS_FILE: &str = "status.json";
pub const STOP_REQUEST_FILE: &str = "stop.request";

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Quality {
    #[default]
    FullHd60,
    FullHd30,
    Hd60,
}

impl Quality {
    pub fn formats(self) -> &'static str {
        match self {
            Self::FullHd60 => "40 00 02 10 000001E1 00000000 00000000 00 0000 0000 00 none none",
            Self::FullHd30 => "38 00 02 10 000000A1 00000000 00000000 00 0000 0000 00 none none",
            Self::Hd60 => "30 00 02 02 00000061 00000000 00000000 00 0000 0000 00 none none",
        }
    }
    pub fn label(self) -> &'static str {
        match self {
            Self::FullHd60 => "1080p - target 60 FPS",
            Self::FullHd30 => "1080p - target 30 FPS",
            Self::Hd60 => "720p - target 60 FPS",
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    pub quality: Quality,
    pub scroll_speed: u32,
    pub always_on_top: bool,
    pub window_width: i32,
    pub window_height: i32,
    /// Experimental audio playback; off until it has been tried on hardware.
    pub audio: bool,
    /// Ask on this PC before a phone that is not in `allowed_phones` connects.
    pub ask_before_connecting: bool,
    /// Windows peer IDs of the phones someone chose not to be asked about again.
    pub allowed_phones: Vec<String>,
}

/// The most phones remembered; the oldest is forgotten first.
const MAX_ALLOWED_PHONES: usize = 32;

impl Settings {
    pub fn remembers(&self, id: &str) -> bool {
        !id.is_empty() && self.allowed_phones.iter().any(|known| known == id)
    }
    pub fn remember(&mut self, id: &str) {
        if id.is_empty() || self.remembers(id) {
            return;
        }
        if self.allowed_phones.len() >= MAX_ALLOWED_PHONES {
            self.allowed_phones.remove(0);
        }
        self.allowed_phones.push(id.to_owned());
    }
}

/// `ADAPT_DEX_ASK`: "0" (or false, no, off) admits without asking, unset leaves
/// it to the setting. Any other value asks, so a typing error cannot open the receiver.
pub fn ask_override(value: Option<&str>) -> Option<bool> {
    let value = value?.trim().to_ascii_lowercase();
    (!value.is_empty()).then(|| !matches!(value.as_str(), "0" | "false" | "no" | "off"))
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            quality: Quality::FullHd60,
            scroll_speed: 60,
            always_on_top: false,
            window_width: 1100,
            window_height: 760,
            audio: false,
            ask_before_connecting: true,
            allowed_phones: Vec::new(),
        }
    }
}

pub fn data_dir() -> Result<PathBuf> {
    data_dir_from(std::env::var_os("ADAPT_DEX_DATA_DIR"), std::env::var_os("LOCALAPPDATA"))
}

fn data_dir_from(override_dir: Option<OsString>, local_app_data: Option<OsString>) -> Result<PathBuf> {
    if let Some(value) = override_dir {
        let path = PathBuf::from(value);
        if !path.is_absolute() { bail!("ADAPT session directory must be absolute"); }
        return Ok(path);
    }
    Ok(PathBuf::from(
        local_app_data.context("Windows local app data is unavailable")?,
    )
    .join("DeXDesk"))
}

/// Remove a `stop.request` left by an earlier run. Nothing else deletes it, so
/// without this a request that stopped one run would stop every later run
/// within a second of starting. Returns whether a file was removed.
pub fn clear_stale_stop_request(directory: &Path) -> bool {
    let request = directory.join(STOP_REQUEST_FILE);
    request.is_file() && fs::remove_file(request).is_ok()
}

pub fn load() -> Result<Settings> {
    load_from(&data_dir()?)
}

fn load_from(directory: &Path) -> Result<Settings> {
    let path = directory.join("settings.json");
    let data = match fs::read(&path) {
        Ok(data) => data,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Settings::default()),
        Err(e) => return Err(e).context("Could not read DeXDesk settings"),
    };
    let settings: Settings =
        serde_json::from_slice(&data).context("DeXDesk settings are invalid")?;
    validate(&settings)?;
    Ok(settings)
}

fn validate(settings: &Settings) -> Result<()> {
    if !(30..=120).contains(&settings.scroll_speed)
        || !(640..=8192).contains(&settings.window_width)
        || !(480..=8192).contains(&settings.window_height)
    {
        bail!("DeXDesk settings contain an out-of-range value");
    }
    Ok(())
}

/// What a change does when the settings file exists but cannot be used.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Damaged {
    /// Report it and leave the file alone.
    Keep,
    /// Replace it with the values in use: only when the user asked to save.
    Replace,
}

/// Change some settings and save them, and return what is in use from now on.
/// The change is made to what is saved now, so nothing else that was saved
/// meanwhile is lost. Nothing here may loosen who can connect except `change`
/// itself: see `stricter`.
pub fn update(current: &Settings, damaged: Damaged, change: impl FnOnce(&mut Settings)) -> Result<Settings> {
    update_in(&data_dir()?, current, damaged, change)
}

fn update_in(directory: &Path, current: &Settings, damaged: Damaged, change: impl FnOnce(&mut Settings)) -> Result<Settings> {
    fs::create_dir_all(directory)?;
    let _lock = lock(directory)?;
    let saved = match directory.join("settings.json").try_exists() {
        Ok(false) => Ok(current.clone()),
        Ok(true) => load_from(directory),
        Err(error) => Err(error).context("Could not read DeXDesk settings"),
    };
    let mut settings = match saved {
        Ok(saved) => stricter(saved, current),
        Err(_) if damaged == Damaged::Replace => current.clone(),
        Err(error) => return Err(error),
    };
    change(&mut settings);
    save_in(directory, &settings)?;
    Ok(settings)
}

/// Take over `saved`, but keep asking if this run asks, and do not take over
/// phones this run has not allowed. An edited file can loosen these two only at
/// the next start, never as a side effect of saving something else.
fn stricter(mut saved: Settings, current: &Settings) -> Settings {
    saved.ask_before_connecting |= current.ask_before_connecting;
    saved.allowed_phones.retain(|phone| current.allowed_phones.contains(phone));
    saved
}

/// Held while the file is read, changed and replaced, so that two running
/// copies cannot undo each other's change. Windows releases it with the process.
fn lock(directory: &Path) -> Result<fs::File> {
    let file = fs::OpenOptions::new().create(true).truncate(false).write(true)
        .open(directory.join("settings.lock"))
        .context("Could not lock DeXDesk settings")?;
    for _ in 0..40 {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(fs::TryLockError::WouldBlock) => std::thread::sleep(std::time::Duration::from_millis(50)),
            Err(fs::TryLockError::Error(error)) => return Err(error).context("Could not lock DeXDesk settings"),
        }
    }
    bail!("Another copy of this program is saving settings")
}

fn save_in(directory: &Path, settings: &Settings) -> Result<()> {
    validate(settings)?;
    fs::create_dir_all(directory)?;
    let path = directory.join("settings.json");
    let temporary = directory.join("settings.pending.json");
    fs::write(&temporary, serde_json::to_vec_pretty(settings)?)
        .context("Could not write DeXDesk settings")?;
    fs::rename(&temporary, &path).context("Could not replace DeXDesk settings")
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn target_does_not_remove_compatible_lower_refresh_mode() {
        let fields: Vec<_> = Quality::FullHd60.formats().split_whitespace().collect();
        let cea = u32::from_str_radix(fields[4], 16).unwrap();
        assert_eq!(cea & 0x180, 0x180);
        assert_eq!(
            serde_json::from_str::<Settings>("{}").unwrap().scroll_speed,
            60
        );
        assert!(validate(&Settings {
            scroll_speed: 0,
            ..Settings::default()
        })
        .is_err());
    }

    #[test]
    fn settings_saved_by_an_older_receiver_ask_before_connecting() {
        let old: Settings = serde_json::from_str(r#"{"quality":"full_hd60","scroll_speed":60}"#).unwrap();
        assert!(old.ask_before_connecting && old.allowed_phones.is_empty());
    }

    #[test]
    fn only_a_clear_no_turns_asking_off() {
        assert_eq!(ask_override(None), None);
        assert_eq!(ask_override(Some(" ")), None);
        for value in ["0", "false", "No", " off "] {
            assert_eq!(ask_override(Some(value)), Some(false), "{value}");
        }
        for value in ["1", "true", "flase", "-0"] {
            assert_eq!(ask_override(Some(value)), Some(true), "{value}");
        }
    }

    #[test]
    fn a_remembered_phone_is_matched_exactly_and_the_list_is_bounded() {
        let mut settings = Settings::default();
        assert!(!settings.remembers("") && !settings.remembers("a"));
        settings.remember("");
        settings.remember("a");
        settings.remember("a");
        assert_eq!(settings.allowed_phones, ["a"]);
        assert!(settings.remembers("a") && !settings.remembers("A") && !settings.remembers("ab"));
        for n in 0..MAX_ALLOWED_PHONES {
            settings.remember(&format!("phone-{n}"));
        }
        assert_eq!(settings.allowed_phones.len(), MAX_ALLOWED_PHONES);
        assert!(!settings.remembers("a") && settings.remembers("phone-31"));
    }

    #[test]
    fn the_data_directory_override_must_be_absolute_and_wins_over_local_app_data() {
        let absolute = std::env::temp_dir().join("adapt-data");
        assert_eq!(
            data_dir_from(Some(absolute.clone().into_os_string()), Some("ignored".into())).unwrap(),
            absolute
        );
        assert!(data_dir_from(Some("relative\\dir".into()), Some("ignored".into())).is_err());
        assert!(data_dir_from(Some("".into()), None).is_err());
    }

    #[test]
    fn the_default_data_directory_is_under_local_app_data() {
        let base = std::env::temp_dir();
        assert_eq!(
            data_dir_from(None, Some(base.clone().into_os_string())).unwrap(),
            base.join("DeXDesk")
        );
        assert!(data_dir_from(None, None).is_err());
    }

    #[test]
    fn an_update_keeps_what_was_saved_meanwhile_and_a_failed_one_changes_nothing() {
        let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-settings-update", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        let mut current = Settings { scroll_speed: 70, ..Settings::default() };
        current = update_in(&directory, &current, Damaged::Keep, |settings| settings.audio = true).unwrap();
        assert!(current.audio && current.scroll_speed == 70, "no file yet: the values in use are kept");

        let mut elsewhere = current.clone();
        elsewhere.remember("a");
        elsewhere.quality = Quality::Hd60;
        save_in(&directory, &elsewhere).unwrap();
        current.remember("a");
        current = update_in(&directory, &current, Damaged::Keep, |settings| settings.scroll_speed = 90).unwrap();
        let saved = load_from(&directory).unwrap();
        for settings in [&current, &saved] {
            assert!(settings.remembers("a") && settings.quality == Quality::Hd60);
            assert!(settings.audio && settings.scroll_speed == 90);
        }

        assert!(update_in(&directory, &current, Damaged::Keep, |settings| settings.scroll_speed = 5).is_err());
        assert_eq!(current.scroll_speed, 90);
        assert_eq!(load_from(&directory).unwrap().scroll_speed, 90);

        fs::write(directory.join("settings.json"), b"not json").unwrap();
        assert!(update_in(&directory, &current, Damaged::Keep, |settings| settings.always_on_top = true).is_err());
        assert_eq!(fs::read(directory.join("settings.json")).unwrap(), b"not json", "a damaged file is left alone");
        current = update_in(&directory, &current, Damaged::Replace, |settings| settings.always_on_top = true).unwrap();
        assert!(load_from(&directory).unwrap().always_on_top, "saving on request replaces it");

        // A folder in the way of the temporary file makes writing impossible.
        fs::create_dir(directory.join("settings.pending.json")).unwrap();
        assert!(update_in(&directory, &current, Damaged::Keep, |settings| settings.audio = false).is_err());
        assert!(current.audio && load_from(&directory).unwrap().audio);
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn saving_something_else_never_loosens_who_can_connect() {
        let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-settings-strict", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        let mut current = Settings::default();
        current.remember("known");
        assert!(current.ask_before_connecting);

        // Another copy, or an editor, turned asking off and allowed a phone.
        let mut elsewhere = current.clone();
        elsewhere.ask_before_connecting = false;
        elsewhere.remember("stranger");
        fs::create_dir_all(&directory).unwrap();
        save_in(&directory, &elsewhere).unwrap();
        let after = update_in(&directory, &current, Damaged::Keep, |settings| settings.window_width = 900).unwrap();
        assert!(after.ask_before_connecting && after.remembers("known") && !after.remembers("stranger"));
        let after = update_in(&directory, &current, Damaged::Keep, |settings| settings.allowed_phones.clear()).unwrap();
        assert!(after.ask_before_connecting && after.allowed_phones.is_empty());

        // A stricter file is taken over, and the user's own choice still counts.
        save_in(&directory, &Settings::default()).unwrap();
        let after = update_in(&directory, &current, Damaged::Keep, |settings| settings.window_width = 950).unwrap();
        assert!(!after.remembers("known"));
        let after = update_in(&directory, &after, Damaged::Keep, |settings| settings.ask_before_connecting = false).unwrap();
        assert!(!after.ask_before_connecting && !load_from(&directory).unwrap().ask_before_connecting);
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn two_writers_at_once_lose_no_change() {
        let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-settings-writers", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        let start = Settings { scroll_speed: 30, window_width: 700, ..Settings::default() };
        fs::create_dir_all(&directory).unwrap();
        save_in(&directory, &start).unwrap();
        std::thread::scope(|scope| {
            scope.spawn(|| for _ in 0..40 {
                update_in(&directory, &start, Damaged::Keep, |settings| settings.scroll_speed += 1).unwrap();
            });
            scope.spawn(|| for _ in 0..40 {
                update_in(&directory, &start, Damaged::Keep, |settings| settings.window_width += 1).unwrap();
            });
        });
        let saved = load_from(&directory).unwrap();
        assert_eq!((saved.scroll_speed, saved.window_width), (70, 740));
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn a_stale_stop_request_is_removed_once_and_only_that_file() {
        let directory = std::env::temp_dir().join(format!("dexdesk-test-{}-settings-stop-request", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        fs::create_dir_all(&directory).unwrap();
        assert!(!clear_stale_stop_request(&directory), "nothing to remove");
        fs::write(directory.join(STOP_REQUEST_FILE), b"stop").unwrap();
        fs::write(directory.join(STATUS_FILE), b"{}").unwrap();
        assert!(clear_stale_stop_request(&directory));
        assert!(!directory.join(STOP_REQUEST_FILE).exists());
        assert!(directory.join(STATUS_FILE).exists(), "other files are untouched");
        assert!(!clear_stale_stop_request(&directory));
        // A directory with that name is not a request file and is left alone.
        fs::create_dir(directory.join(STOP_REQUEST_FILE)).unwrap();
        assert!(!clear_stale_stop_request(&directory));
        let _ = fs::remove_dir_all(&directory);
    }
}

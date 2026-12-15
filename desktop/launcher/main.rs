//! Stable console entry for a versioned desktop installation.

#![cfg_attr(windows, windows_subsystem = "console")]

use std::env;
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{self, Command};

#[cfg(unix)]
mod unix;

type LaunchResult<T> = Result<T, String>;

const MAX_BUILD_ID: usize = 128;
const PYTHON_EXECUTABLE: &str = if cfg!(windows) {
    "python.exe"
} else {
    "bin/python3.12"
};

fn entry_module(launcher: &Path) -> LaunchResult<&'static str> {
    let name = launcher.file_name().and_then(|name| name.to_str());
    #[cfg(windows)]
    let lowercase_name = name.map(str::to_ascii_lowercase);
    #[cfg(windows)]
    let name = lowercase_name
        .as_deref()
        .and_then(|name| name.strip_suffix(".exe"));

    match name {
        Some("aiteam" | "aiteam-app") => Ok("aiteam"),
        Some("aiteam-host") => Ok("aiteam.desktop.host"),
        _ => Err(format!(
            "unrecognized desktop launcher name at {launcher:?}"
        )),
    }
}

fn valid_build_id(build_id: &str) -> bool {
    let mut bytes = build_id.bytes();
    if build_id.len() > MAX_BUILD_ID
        || !bytes
            .next()
            .is_some_and(|byte| byte.is_ascii_alphanumeric())
        || !bytes.all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
        || build_id.ends_with('.')
    {
        return false;
    }

    let uppercase = build_id.to_ascii_uppercase();
    if matches!(uppercase.as_str(), "CURRENT" | "PREVIOUS" | "VERSIONS") {
        return false;
    }
    // Windows reserves device names with any file extension as well.
    let stem = uppercase.split('.').next().unwrap_or_default();
    !matches!(stem, "CON" | "PRN" | "AUX" | "NUL")
        && !matches!(
            stem.as_bytes(),
            [b'C', b'O', b'M', b'1'..=b'9'] | [b'L', b'P', b'T', b'1'..=b'9']
        )
}

enum Resource {
    File,
    Directory,
}

fn resolve(path: &Path, label: &str, resource: Resource) -> LaunchResult<PathBuf> {
    let resolved = path
        .canonicalize()
        .map_err(|error| format!("cannot resolve {label} at {path:?}: {error}"))?;
    let metadata = fs::metadata(&resolved)
        .map_err(|error| format!("cannot inspect {label} at {path:?}: {error}"))?;
    match resource {
        Resource::File if !metadata.is_file() => {
            Err(format!("{label} at {path:?} must be a regular file"))
        }
        Resource::Directory if !metadata.is_dir() => {
            Err(format!("{label} at {path:?} must be a directory"))
        }
        _ => Ok(resolved),
    }
}

fn require_direct_resource(path: &Path, label: &str, resource: Resource) -> LaunchResult<()> {
    let resolved = resolve(path, label, resource)?;
    if resolved != path {
        return Err(format!("{label} at {path:?} redirects to {resolved:?}"));
    }
    Ok(())
}

fn read_current(root: &Path) -> LaunchResult<String> {
    let path = root.join("CURRENT");
    require_direct_resource(&path, "CURRENT", Resource::File)?;
    let mut contents = String::new();
    // Allow CRLF plus one byte to detect input beyond the maximum length.
    File::open(&path)
        .and_then(|file| {
            file.take((MAX_BUILD_ID + 3) as u64)
                .read_to_string(&mut contents)
        })
        .map_err(|error| format!("cannot read CURRENT at {path:?}: {error}"))?;
    let build_id = contents
        .strip_suffix("\r\n")
        .or_else(|| contents.strip_suffix('\n'))
        .unwrap_or(&contents);
    if !valid_build_id(build_id) {
        return Err(format!(
            "invalid CURRENT at {path:?}: expected one valid build ID"
        ));
    }
    Ok(build_id.to_owned())
}

fn selected_python(version: &Path) -> LaunchResult<PathBuf> {
    let python_root = version.join("python");
    let executable = python_root.join(PYTHON_EXECUTABLE);
    let resolved = resolve(&executable, "bundled Python", Resource::File)?;
    if !resolved.starts_with(&python_root) {
        return Err(format!(
            "bundled Python at {executable:?} redirects outside its runtime to {resolved:?}"
        ));
    }
    Ok(executable)
}

fn isolate_python(command: &mut Command) {
    command.args(["-I", "-B", "-X", "utf8"]);
    for (name, _) in env::vars_os() {
        let uppercase = name.to_string_lossy().to_ascii_uppercase();
        if uppercase.starts_with("PYTHON")
            || uppercase.starts_with("_PYTHON_")
            || matches!(uppercase.as_str(), "__PYVENV_LAUNCHER__" | "VIRTUAL_ENV")
        {
            command.env_remove(name);
        }
    }
    // Product code also invokes sys.executable without interpreter flags.
    command.envs([
        ("PYTHONSAFEPATH", "1"),
        ("PYTHONNOUSERSITE", "1"),
        ("PYTHONDONTWRITEBYTECODE", "1"),
        ("PYTHONUTF8", "1"),
    ]);
}

fn launch() -> LaunchResult<i32> {
    let launcher = env::current_exe()
        .and_then(|path| path.canonicalize())
        .map_err(|error| format!("cannot locate the desktop launcher: {error}"))?;
    let module = entry_module(&launcher)?;
    let root = launcher.parent().ok_or("missing installation directory")?;
    let build_id = read_current(root)?;
    let versions = root.join("versions");
    require_direct_resource(&versions, "versions directory", Resource::Directory)?;
    let version = versions.join(&build_id);
    require_direct_resource(&version, "selected version directory", Resource::Directory)?;

    let mut command = Command::new(selected_python(&version)?);
    isolate_python(&mut command);
    command
        .env("AITEAM_DESKTOP_ROOT", root)
        .env("AITEAM_DESKTOP_VERSION_DIR", &version)
        .env("AITEAM_BUILD_ID", build_id)
        .args(["-m", module])
        .args(env::args_os().skip(1));
    run(command)
}

#[cfg(unix)]
fn run(command: Command) -> LaunchResult<i32> {
    unix::replace(&command).map_err(|error| {
        format!(
            "cannot run bundled Python at {:?}: {error}",
            command.get_program()
        )
    })
}

#[cfg(windows)]
fn run(mut command: Command) -> LaunchResult<i32> {
    use std::os::windows::process::CommandExt;

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        #[link_name = "GetConsoleCP"]
        fn get_console_cp() -> u32;
    }

    // SAFETY: This Win32 call takes no arguments and only reads the console state.
    if unsafe { get_console_cp() } == 0 {
        // Preserve the GUI caller's pipes without allocating a console for Python.
        command.creation_flags(CREATE_NO_WINDOW);
    }

    command
        .status()
        .map_err(|error| {
            format!(
                "cannot run bundled Python at {:?}: {error}",
                command.get_program()
            )
        })?
        .code()
        .ok_or_else(|| "bundled Python exited without a status code".into())
}

fn main() {
    match launch() {
        Ok(code) => process::exit(code),
        Err(error) => {
            eprintln!("desktop launcher: {error}");
            process::exit(1);
        }
    }
}

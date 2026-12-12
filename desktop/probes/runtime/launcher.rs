//! Native launcher for the desktop runtime probe.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{self, Command};

type LaunchResult<T> = Result<T, Box<dyn std::error::Error>>;

fn active_version() -> LaunchResult<PathBuf> {
    let launcher = env::current_exe()?.canonicalize()?;
    let root = launcher.parent().ok_or("missing installation directory")?;
    let current = fs::read_to_string(root.join("CURRENT"))?;
    let version = current
        .strip_suffix("\r\n")
        .or_else(|| current.strip_suffix('\n'))
        .unwrap_or(&current);
    if matches!(version, "" | "." | "..")
        || version.len() > 200
        || !version
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
    {
        return Err("invalid CURRENT: expected one build name".into());
    }
    Ok(root.join("versions").join(version))
}

fn python_command(version: &Path) -> Command {
    let python = version.join(if cfg!(windows) {
        "python/python.exe"
    } else {
        "python/bin/python3.12"
    });
    let mut command = Command::new(python);
    command.args(["-I", "-B", "-X", "utf8"]);
    // Product code also invokes sys.executable without flags. Keep those children
    // isolated from the caller's project, user site and interpreter overrides.
    for (name, _) in env::vars_os() {
        let upper = name.to_string_lossy().to_ascii_uppercase();
        if upper.starts_with("PYTHON")
            || matches!(upper.as_str(), "__PYVENV_LAUNCHER__" | "VIRTUAL_ENV")
        {
            command.env_remove(name);
        }
    }
    command.envs([
        ("PYTHONSAFEPATH", "1"),
        ("PYTHONNOUSERSITE", "1"),
        ("PYTHONDONTWRITEBYTECODE", "1"),
        ("PYTHONUTF8", "1"),
    ]);
    command
}

fn launch() -> LaunchResult<i32> {
    let mut args = env::args_os().skip(1);
    let entry = args.next().ok_or("expected api, mcp, hook, or cli")?;
    let version = active_version()?;
    let mut command = python_command(&version);
    match entry.to_str() {
        Some("api" | "mcp" | "cli") => {
            command.args(["-m", "b0_runtime_fixture"]).arg(entry);
        }
        Some("hook") => {
            command.arg(version.join("hooks").join("entry.py"));
        }
        _ => return Err("expected api, mcp, hook, or cli".into()),
    }
    command.args(args);
    run(command)
}

#[cfg(unix)]
fn run(mut command: Command) -> LaunchResult<i32> {
    use std::os::unix::process::CommandExt;

    let error = command.exec();
    Err(format!(
        "could not run bundled Python at {:?}: {error}",
        command.get_program()
    )
    .into())
}

#[cfg(windows)]
fn run(mut command: Command) -> LaunchResult<i32> {
    let status = command.status().map_err(|error| {
        format!(
            "could not run bundled Python at {:?}: {error}",
            command.get_program()
        )
    })?;
    status
        .code()
        .ok_or_else(|| "bundled Python exited without a status code".into())
}

fn main() {
    match launch() {
        Ok(code) => process::exit(code),
        Err(error) => {
            eprintln!("desktop runtime probe: {error}");
            process::exit(1);
        }
    }
}

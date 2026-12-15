//! Replace the POSIX launcher directly, retaining its process identity.

use std::collections::BTreeMap;
use std::env;
use std::ffi::{c_char, c_int, CString};
use std::io;
use std::iter;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::process::Command;
use std::ptr;

unsafe extern "C" {
    fn execve(
        program: *const c_char,
        argv: *const *const c_char,
        envp: *const *const c_char,
    ) -> c_int;
}

pub(super) fn replace(command: &Command) -> io::Result<i32> {
    let arguments = iter::once(command.get_program())
        .chain(command.get_args())
        .map(|arg| CString::new(arg.as_bytes()))
        .collect::<Result<Vec<_>, _>>()?;

    let mut environment: BTreeMap<_, _> = env::vars_os().collect();
    for (name, value) in command.get_envs() {
        if let Some(value) = value {
            environment.insert(name.to_owned(), value.to_owned());
        } else {
            environment.remove(name);
        }
    }
    let environment = environment
        .into_iter()
        .map(|(mut name, value)| {
            name.push("=");
            name.push(value);
            CString::new(name.into_vec())
        })
        .collect::<Result<Vec<_>, _>>()?;

    let argv = c_pointers(&arguments);
    let envp = c_pointers(&environment);
    // SAFETY: The strings and null-terminated pointer arrays live until
    // execve either replaces this process or returns an error.
    unsafe { execve(argv[0], argv.as_ptr(), envp.as_ptr()) };
    Err(io::Error::last_os_error())
}

fn c_pointers(strings: &[CString]) -> Vec<*const c_char> {
    strings
        .iter()
        .map(|string| string.as_ptr())
        .chain(iter::once(ptr::null()))
        .collect()
}

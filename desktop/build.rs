use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=launcher.rc");
    println!("cargo:rerun-if-changed=StrataLauncher.ico");
    let target = env::var("TARGET").unwrap();
    if !target.ends_with("windows-msvc") {
        return;
    }
    let res = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("launcher.res");
    let status = find_msvc_tools::find(&target, "rc.exe")
        .unwrap_or_else(|| Command::new("rc.exe"))
        .args(["/nologo", "/fo"])
        .arg(&res)
        .arg("launcher.rc")
        .status()
        .expect("Windows SDK resource compiler (rc.exe) is required");
    assert!(status.success(), "Could not compile the launcher icon");
    println!("cargo:rustc-link-arg-bin=StrataLauncher={}", res.display());
}

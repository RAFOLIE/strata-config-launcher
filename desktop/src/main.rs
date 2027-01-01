#![windows_subsystem = "windows"]
mod actions;
mod api;
mod assets;
mod benchmark;
mod config;
mod desktop;
mod engine;
mod forward;
mod network;
mod parameters;
mod process;
mod runtime;
mod telemetry;
mod ui;
mod window;
fn main() {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    let port = args
        .windows(2)
        .find(|w| w[0] == "--port")
        .map(|w| w[1].parse::<u16>().expect("port"))
        .unwrap_or(8787);
    let base = std::env::current_exe()
        .unwrap()
        .parent()
        .unwrap()
        .to_owned();
    if let Some(action) = args
        .iter()
        .find(|s| matches!(s.as_str(), "--publish-ui" | "--rollback-ui"))
    {
        if let Err(e) = ui::switch(&base, action == "--rollback-ui") {
            if !args.iter().any(|s| s == "--quiet") {
                window::alert(&e.to_string())
            }
            std::process::exit(1)
        }
        return;
    }
    if args.iter().any(|s| s == "--client") {
        if !window::focus_client(port) {
            window::client(base, port)
        }
        return;
    }
    let headless = args.iter().any(|s| s == "--headless");
    if !headless && window::focus(port) {
        return;
    }
    let app = match api::bind(base.clone(), port) {
        Ok(a) => a,
        Err(e) => {
            if !headless && !window::focus(port) {
                window::alert(&format!("启动失败：{e}"))
            }
            std::process::exit(1)
        }
    };
    if headless {
        api::serve(app)
    } else {
        window::run(base, port, app)
    }
}

#[cfg(test)]
#[test]
fn migration_snapshot() {
    use serde_json::json;
    let Ok(dir) = std::env::var("STRATA_FIXTURE") else {
        return;
    };
    let base = std::path::Path::new(&dir);
    let root = base.join(std::env::var("STRATA_ROOT").unwrap());
    parameters::load(include_str!("../../parameters.json")).unwrap();
    let layout = config::Layout::load(base, config::defaults(&root, 47831)).unwrap();
    let result = json!({"profiles":layout.profiles,"profile_layout":layout.layout(),
     "runtime":layout.profiles.iter().map(|p|runtime::standalone(&root,base,p,47831,"fixture").ok()).collect::<Vec<_>>(),
     "args":layout.profiles.iter().map(parameters::args).collect::<Vec<_>>(),
     "engines":assets::engines(&root),"assets":assets::scan(&root,&assets::dirs(base,None).unwrap()),"libs":assets::libs(&root)});
    config::write(base.join("actual.json"), &result).unwrap();
}

#[cfg(test)]
#[test]
#[ignore = "started by tests/engine_native.py"]
fn private_server() {
    let port = std::env::var("STRATA_TEST_SERVER")
        .unwrap()
        .parse()
        .unwrap();
    let base = std::env::current_dir().unwrap();
    assert!(base.join("control/serve/server.py").is_file());
    api::serve(api::bind(base, port).unwrap())
}

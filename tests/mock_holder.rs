use std::{env, fs, path::Path, thread::sleep, time::Duration};
fn main() {
    let args: Vec<_> = env::args().collect();
    let pid = Path::new(&args[3]).join("pid");
    match args[1].as_str() {
        "--hold" => {
            fs::write(&pid, std::process::id().to_string()).unwrap();
            for _ in 0..600 {
                if !pid.exists() {
                    break;
                }
                sleep(Duration::from_millis(50))
            }
        }
        "--status" => {
            if let Ok(s) = fs::read_to_string(&pid) {
                println!(r#"{{"status":"ready","holder_pid":{s}}}"#)
            }
        }
        "--stop" => {
            let _ = fs::remove_file(pid);
        }
        _ => panic!(),
    }
}

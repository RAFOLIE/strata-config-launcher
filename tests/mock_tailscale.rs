use std::{env, fs, path::Path};
fn main() {
    let args: Vec<_> = env::args().skip(1).collect();
    let file = Path::new("mock-rule.json");
    match args
        .iter()
        .map(String::as_str)
        .collect::<Vec<_>>()
        .as_slice()
    {
        ["status", "--json"] => println!(
            r#"{{"BackendState":"Running","TailscaleIPs":["100.88.77.66"],"Self":{{"DNSName":"fixture.invalid."}}}}"#
        ),
        ["serve", "status", "--json"] => {
            println!("{}", fs::read_to_string(file).unwrap_or("{}".into()))
        }
        ["serve", "--bg", flag, target] => {
            let port = flag.strip_prefix("--tcp=").unwrap();
            assert_eq!(*target, format!("tcp://127.0.0.1:{port}"));
            fs::write(
                file,
                format!(r#"{{"TCP":{{"{port}":{{"TCPForward":"127.0.0.1:{port}"}}}}}}"#),
            )
            .unwrap()
        }
        ["serve", _, "off"] => fs::remove_file(file).unwrap(),
        _ => panic!(),
    }
}

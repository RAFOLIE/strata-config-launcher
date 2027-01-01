use std::{fs, io, path::Path};
use uuid::Uuid;

const FALLBACK: &str = include_str!("../../backups/original.html");

fn page(path: &Path) -> io::Result<String> {
    let html = fs::read_to_string(path)?;
    if ![
        "<html",
        "</html>",
        "id=\"btnStart\"",
        "id=\"profilesToggle\"",
        "<script type=\"module\">",
        "/api/state",
    ]
    .iter()
    .all(|token| html.contains(token))
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "页面不完整，已取消操作",
        ));
    }
    Ok(html)
}

pub fn live(base: &Path) -> String {
    page(&base.join("frontend/index.html")).unwrap_or_else(|_| FALLBACK.to_owned())
}

// Local command only. Stage on the target volume before replacing the live page.
pub fn switch(base: &Path, rollback: bool) -> io::Result<()> {
    let backups = base.join("backups");
    let dir = base.join("frontend");
    fs::create_dir_all(&backups)?;
    fs::create_dir_all(&dir)?;
    let id = Uuid::new_v4();
    let previous = backups.join("previous.html");
    let source = if rollback {
        previous.clone()
    } else {
        base.join("index.html")
    };
    let next = page(&source)?;
    let target = dir.join("index.html");
    let old = if target.try_exists()? {
        page(&target)?
    } else {
        FALLBACK.to_owned()
    };
    if old == next {
        return Ok(());
    }
    let name = format!("{}-{id}.html", chrono::Local::now().format("%Y%m%d-%H%M%S"));
    fs::write(backups.join(name), &old)?;
    let stage = backups.join(format!("{id}.tmp"));
    fs::write(&stage, old)?;
    fs::rename(stage, previous)?;
    let stage = dir.join(format!("{id}.tmp"));
    fs::write(&stage, next)?;
    fs::rename(stage, target)
}

pub fn workspace(base: &Path) -> io::Result<String> {
    page(&base.join("index.html"))
}

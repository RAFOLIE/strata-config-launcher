use crate::{
    actions::output,
    config::{Result, array, text},
};
use serde_json::{Value as V, json};
use std::{
    net::Ipv4Addr,
    process::Command,
    sync::Mutex,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::ERROR_BUFFER_OVERFLOW, NetworkManagement::IpHelper::*, Networking::WinSock::*,
};

fn adapters() -> Vec<(Ipv4Addr, u8, bool)> {
    let mut result = vec![];
    let mut bytes = 16384;
    // Adapter and address pointers remain inside the aligned buffer for this traversal.
    unsafe {
        loop {
            let mut buf = vec![0u64; (bytes as usize).div_ceil(8)];
            let mut ptr = buf.as_mut_ptr().cast::<IP_ADAPTER_ADDRESSES_LH>();
            let code = GetAdaptersAddresses(
                AF_INET as u32,
                GAA_FLAG_INCLUDE_GATEWAYS,
                std::ptr::null(),
                ptr,
                &mut bytes,
            );
            if code == ERROR_BUFFER_OVERFLOW {
                continue;
            }
            if code != 0 {
                return vec![];
            }
            while let Some(a) = ptr.as_ref() {
                ptr = a.Next;
                if a.OperStatus != 1 {
                    continue;
                }
                let mut row = MIB_IF_ROW2 {
                    InterfaceLuid: a.Luid,
                    ..Default::default()
                };
                let physical = GetIfEntry2(&mut row) == 0
                    && row.InterfaceAndOperStatusFlags._bitfield & 1 != 0;
                let mut addr = a.FirstUnicastAddress;
                while let Some(item) = addr.as_ref() {
                    addr = item.Next;
                    if item.DadState != IpDadStatePreferred
                        || item.Address.iSockaddrLength < size_of::<SOCKADDR_IN>() as i32
                    {
                        continue;
                    }
                    let Some(sock) = item.Address.lpSockaddr.cast::<SOCKADDR_IN>().as_ref() else {
                        continue;
                    };
                    let ip = Ipv4Addr::from(sock.sin_addr.S_un.S_addr.to_ne_bytes());
                    if !ip.is_private() {
                        continue;
                    }
                    let mut info = MIB_UNICASTIPADDRESS_ROW::default();
                    info.InterfaceLuid = a.Luid;
                    info.Address.Ipv4 = *sock;
                    let eligible =
                        physical && GetUnicastIpAddressEntry(&mut info) == 0 && !info.SkipAsSource;
                    result.push((
                        ip,
                        item.OnLinkPrefixLength,
                        eligible,
                        a.FirstGatewayAddress.is_null(),
                        a.Ipv4Metric,
                    ));
                }
            }
            break;
        }
    }
    result.sort_by_key(|v| (!v.2, v.3, v.4));
    result.into_iter().map(|v| (v.0, v.1, v.2)).collect()
}
pub fn lan() -> Result<V> {
    let (ip, bits, _) = adapters()
        .into_iter()
        .find(|p| p.2 && (8..=30).contains(&p.1))
        .ok_or("未找到可用物理网卡")?;
    Ok(
        json!({"ip":ip,"bits":bits,"key":format!("{}{}",uuid::Uuid::new_v4().simple(),uuid::Uuid::new_v4().simple())}),
    )
}
fn tailscale(args: &[&str]) -> Result<V> {
    let mut c = Command::new("tailscale.exe");
    c.args(args);
    let output = output(&mut c, 8)?;
    if !output.status.success() {
        return Err("请检查 Tailscale 连接与 Serve 权限".into());
    }
    if args.last() == Some(&"--json") {
        serde_json::from_slice(&output.stdout).map_err(|e| e.to_string())
    } else {
        Ok(V::Null)
    }
}
fn addresses(s: &V) -> (String, String) {
    let ip = array(&s["TailscaleIPs"])
        .iter()
        .chain(array(&s["Self"]["TailscaleIPs"]))
        .map(text)
        .find(|v| v.parse::<Ipv4Addr>().is_ok())
        .unwrap_or("");
    (
        ip.into(),
        text(&s["Self"]["DNSName"]).trim_end_matches('.').into(),
    )
}
static CACHE: Mutex<Option<(Instant, V)>> = Mutex::new(None);
static RULE: Mutex<()> = Mutex::new(());
pub fn network() -> V {
    let mut cache = CACHE.lock().unwrap();
    if let Some((t, v)) = cache.as_ref()
        && t.elapsed() < Duration::from_secs(15)
    {
        return v.clone();
    }
    let (ip, dns) = addresses(&tailscale(&["status", "--json"]).unwrap_or_default());
    let ips = adapters()
        .into_iter()
        .map(|p| p.0.to_string())
        .collect::<Vec<_>>();
    let v = json!({"local_ip":"127.0.0.1","tailscale_ip":ip,"tailscale_dns":dns,"primary_lan_ip":ips.first().cloned().unwrap_or_default(),"lan_ips":ips});
    *cache = Some((Instant::now(), v.clone()));
    v
}
fn rule(cfg: &V, port: &str, target: &str) -> Result<bool> {
    if cfg["AllowFunnel"].as_object().is_some_and(|obj| {
        obj.iter()
            .any(|(k, v)| v == true && k.ends_with(&format!(":{port}")))
    }) {
        return Err("该端口已设置 Funnel，请检查 Tailscale 配置".into());
    }
    match cfg["TCP"].get(port) {
        None => Ok(false),
        Some(v) if *v == json!({"TCPForward":target}) => Ok(true),
        _ => Err(format!("端口 {port} 已有其他 Serve 规则，未作修改。")),
    }
}
pub fn serve(b: &V) -> Result<(u16, V)> {
    let _guard = RULE.lock().unwrap();
    let port = b["port"].to_string();
    let target = format!("127.0.0.1:{port}");
    let s = tailscale(&["status", "--json"])?;
    let online = s["BackendState"] == "Running";
    let read = || rule(&tailscale(&["serve", "status", "--json"])?, &port, &target);
    let mut enabled = read()?;
    if let Some(requested) = b["enabled"].as_bool()
        && requested != enabled
    {
        let arg = format!("--tcp={port}");
        if requested {
            if !online {
                return Ok((409, json!({"error":"请先连接 Tailscale。"})));
            }
            tailscale(&["serve", "--bg", &arg, &format!("tcp://{target}")])?;
        } else {
            tailscale(&["serve", &arg, "off"])?;
        }
        enabled = read()?;
        if enabled != requested {
            return Ok((409, json!({"error":"转发状态未更新，请刷新检查。"})));
        }
        *CACHE.lock().unwrap() = None;
    }
    let (ip, dns) = addresses(&s);
    let urls = [ip, dns]
        .into_iter()
        .filter(|s| !s.is_empty() && online && enabled)
        .map(|s| format!("http://{s}:{port}/"))
        .collect::<Vec<_>>();
    Ok((200, json!({"enabled":enabled,"online":online,"urls":urls})))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserve_foreign_rules() {
        let t = "127.0.0.1:8787";
        assert!(!rule(&json!({}), "8787", t).unwrap());
        assert!(rule(&json!({"TCP":{"8787":{"TCPForward":t}}}), "8787", t).unwrap());
        assert!(rule(&json!({"TCP":{"8787":{"TCPForward":"other"}}}), "8787", t).is_err());
        assert!(rule(&json!({"AllowFunnel":{"test:8787":true}}), "8787", t).is_err());
    }
}

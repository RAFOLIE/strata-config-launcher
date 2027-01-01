use std::{
    io,
    net::{Shutdown, TcpListener, TcpStream},
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};

pub struct Forward {
    stop: Arc<AtomicBool>,
    worker: Option<thread::JoinHandle<()>>,
    clients: Arc<Mutex<Vec<Weak<TcpStream>>>>,
    port: u16,
}
impl Forward {
    pub fn new(port: u16, target: u16) -> io::Result<Self> {
        let listener = TcpListener::bind(("0.0.0.0", port))?;
        let port = listener.local_addr()?.port();
        let clients = Arc::new(Mutex::new(Vec::<Weak<TcpStream>>::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let list = clients.clone();
        let cancel = stop.clone();
        let worker = thread::spawn(move || {
            for stream in listener.incoming() {
                if cancel.load(Ordering::Acquire) {
                    break;
                }
                let Ok(stream) = stream else { break };
                let mut peers = list.lock().unwrap();
                peers.retain(|s| s.strong_count() > 0);
                if peers.len() >= 512 {
                    continue;
                }
                let Ok(up) = TcpStream::connect_timeout(
                    &([127, 0, 0, 1], target).into(),
                    Duration::from_millis(750),
                ) else {
                    continue;
                };
                let (client, server) = (Arc::new(stream), Arc::new(up));
                peers.extend([Arc::downgrade(&client), Arc::downgrade(&server)]);
                for (from, to) in [(client.clone(), server.clone()), (server, client)] {
                    thread::spawn(move || {
                        let _ = io::copy(&mut &*from, &mut &*to);
                        let _ = to.shutdown(Shutdown::Write);
                    });
                }
            }
        });
        Ok(Self {
            worker: Some(worker),
            clients,
            stop,
            port,
        })
    }
}
impl Drop for Forward {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let _ = TcpStream::connect_timeout(
            &([127, 0, 0, 1], self.port).into(),
            Duration::from_millis(500),
        );
        if let Some(h) = self.worker.take() {
            let _ = h.join();
        }
        for client in self
            .clients
            .lock()
            .unwrap()
            .iter()
            .filter_map(Weak::upgrade)
        {
            let _ = client.shutdown(Shutdown::Both);
        }
    }
}

#[cfg(test)]
#[test]
fn bidirectional_forward_and_close() {
    use std::io::{Read, Write};
    let dest = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let fwd = Forward::new(0, dest.local_addr().unwrap().port()).unwrap();
    let port = fwd.port;
    let mut client = TcpStream::connect(("127.0.0.1", port)).unwrap();
    let (mut server, _) = dest.accept().unwrap();
    for peer in [&client, &server] {
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap()
    }
    client.write_all(b"ping").unwrap();
    let mut bytes = [0u8; 4];
    server.read_exact(&mut bytes).unwrap();
    assert_eq!(&bytes, b"ping");
    server.write_all(b"pong").unwrap();
    client.read_exact(&mut bytes).unwrap();
    assert_eq!(&bytes, b"pong");
    drop(fwd);
    assert_eq!(client.read(&mut bytes).unwrap_or_default(), 0);
    assert!(TcpListener::bind(("127.0.0.1", port)).is_ok());
}

//! Takes a Hue bridge's place for one sync box (docs/hue-sync.md, "Without the Hue bridge").
//!
//! Answers the few requests the box makes and receives its colour stream. Only the
//! box's own address is served. Python takes the newest colours when the radio is free.

use std::collections::VecDeque;
use std::io::{self, Read, Write};
use std::net::{IpAddr, SocketAddr, TcpListener, TcpStream, UdpSocket};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering::SeqCst};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use openssl::asn1::{Asn1Integer, Asn1Time};
use openssl::bn::BigNum;
use openssl::ec::{EcGroup, EcKey};
use openssl::error::ErrorStack;
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{ErrorCode, HandshakeError, Ssl, SslContext, SslMethod, SslStream};
use openssl::x509::extension::{AuthorityKeyIdentifier, BasicConstraints, ExtendedKeyUsage, KeyUsage, SubjectKeyIdentifier};
use openssl::x509::{X509NameBuilder, X509NameRef, X509Ref, X509};
use serde_json::{json, Value};

use crate::colour::{self, Zone};

const MAX_HEAD: usize = 16 * 1024;
const MAX_BODY: usize = 64 * 1024;
const MAX_CONNECTIONS: usize = 16;
const IDLE: Duration = Duration::from_secs(60);
/// Keeps the box's event connection from looking dead.
const EVENT_BEAT: Duration = Duration::from_secs(15);
const HANDSHAKE: Duration = Duration::from_secs(10);
/// A real bridge ends a stream after this long without colours.
const SILENCE: Duration = Duration::from_secs(10);
const TICK: Duration = Duration::from_millis(500);
const REQUESTS_KEPT: usize = 40;
const CLIENT_HELLO: u8 = 1;
/// The box is known to need CBC-SHA; it is weak by today's rules, hence the level.
const CIPHERS: &str = "PSK-AES128-GCM-SHA256:PSK-AES128-CBC-SHA256:PSK-AES128-CBC-SHA:PSK-AES128-CCM8:@SECLEVEL=0";

pub struct Config {
    pub ip: IpAddr,
    pub https_port: u16,
    pub stream_port: u16,
    pub box_ip: IpAddr,
    pub username: String,
    pub client_key: Vec<u8>,
    /// Who the username belongs to; the stream signs in with it.
    pub app_id: String,
    pub cert_pem: String,
    pub key_pem: String,
    pub short: Value,
    pub resources: Vec<Value>,
    pub area: String,
}

impl Config {
    pub fn from_json(v: &Value) -> Result<Self, String> {
        let text = |k: &str| v[k].as_str().filter(|s| !s.is_empty()).map(String::from).ok_or(format!("{k} is missing"));
        let ip = |k: &str| text(k)?.parse().map_err(|_| format!("{k} isn't an address"));
        let port = |k: &str| v[k].as_u64().and_then(|p| u16::try_from(p).ok()).ok_or(format!("{k} is missing"));
        let client_key = unhex(&text("client_key")?).filter(|k| k.len() == 16).ok_or("client_key must be 32 hex digits")?;
        let resources = v["resources"].as_array().cloned().ok_or("resources is missing")?;
        Ok(Config {
            ip: ip("ip")?, https_port: port("https_port")?, stream_port: port("stream_port")?, box_ip: ip("box_ip")?,
            username: text("username")?, client_key, app_id: text("app_id")?,
            cert_pem: text("cert_pem")?, key_pem: text("key_pem")?, short: v["config"].clone(), resources,
            area: text("area")?,
        })
    }
}

fn unhex(s: &str) -> Option<Vec<u8>> {
    if s.len() % 2 != 0 || !s.is_ascii() {
        return None;
    }
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok()).collect()
}

/// A certificate shaped like a real bridge's, for this id: (certificate, key), PEM.
pub fn identity(bridge_id: &str) -> Result<(String, String), ErrorStack> {
    let key = PKey::from_ec_key(EcKey::generate(&*EcGroup::from_curve_name(Nid::X9_62_PRIME256V1)?)?)?;
    let mut name = X509NameBuilder::new()?;
    name.append_entry_by_text("C", "NL")?;
    name.append_entry_by_text("O", "Philips Hue")?;
    name.append_entry_by_text("CN", bridge_id)?;
    let name = name.build();
    // The issuer field is copied from a finished certificate: without one OpenSSL leaves it empty, which is malformed.
    let first = certificate(bridge_id, &name, &key, None)?;
    let cert = certificate(bridge_id, &name, &key, Some(&first))?;
    let pem = |v: Vec<u8>| String::from_utf8(v).unwrap_or_default();
    Ok((pem(cert.to_pem()?), pem(key.private_key_to_pem_pkcs8()?)))
}

fn certificate(bridge_id: &str, name: &X509NameRef, key: &PKey<Private>, issuer: Option<&X509Ref>) -> Result<X509, ErrorStack> {
    let mut b = X509::builder()?;
    b.set_version(2)?;
    b.set_serial_number(&*Asn1Integer::from_bn(&*BigNum::from_hex_str(bridge_id)?)?)?;
    b.set_subject_name(name)?;
    b.set_issuer_name(name)?;
    b.set_not_before(&*Asn1Time::from_str("20170101000000Z")?)?;
    b.set_not_after(&*Asn1Time::from_str("20380119031407Z")?)?;
    b.set_pubkey(key)?;
    b.append_extension(BasicConstraints::new().critical().build()?)?;
    b.append_extension(KeyUsage::new().critical().digital_signature().build()?)?;
    b.append_extension(ExtendedKeyUsage::new().server_auth().build()?)?;
    let ski = SubjectKeyIdentifier::new().build(&b.x509v3_context(None, None))?;
    b.append_extension(ski)?;
    if issuer.is_some() {
        let aki = AuthorityKeyIdentifier::new().keyid(true).issuer(true).build(&b.x509v3_context(issuer, None))?;
        b.append_extension(aki)?;
    }
    b.sign(key, MessageDigest::sha256())?;
    Ok(b.build())
}

#[derive(Default)]
struct State {
    /// The box asked for the area.
    active: bool,
    streaming: bool,
    /// Counts changes of `active`, for the event connections.
    changes: u64,
    seq: u64,
    latest: Vec<Zone>,
    unreadable: u64,
    colour_space: Option<u8>,
    cipher: Option<String>,
    requests: VecDeque<String>,
    problem: Option<String>,
}

pub struct Shared {
    cfg: Config,
    state: Mutex<State>,
    changed: Condvar,
    stopping: AtomicBool,
    connections: AtomicUsize,
    emit: Box<dyn Fn(Value) + Send + Sync>,
}

impl Shared {
    fn stopping(&self) -> bool {
        self.stopping.load(SeqCst)
    }

    fn set_active(&self, on: bool) {
        let mut s = self.state.lock().unwrap();
        if s.active != on {
            s.active = on;
            s.changes += 1;
            self.changed.notify_all();
        }
    }

    fn set_streaming(&self, on: bool, cipher: Option<String>) {
        {
            let mut s = self.state.lock().unwrap();
            if s.streaming == on {
                return;
            }
            s.streaming = on;
            s.latest.clear();
            if cipher.is_some() {
                s.cipher = cipher;
                s.problem = None;
            }
        }
        (self.emit)(json!({ "event": "stream", "on": on }));
    }

    fn problem(&self, why: String) {
        let news = {
            let mut s = self.state.lock().unwrap();
            let news = s.problem.as_ref() != Some(&why);
            s.problem = Some(why.clone());
            news
        };
        if news {
            (self.emit)(json!({ "event": "problem", "error": why }));
        }
    }

    fn asked(&self, line: String) {
        let mut s = self.state.lock().unwrap();
        // Polls repeat; one line for each run of the same request.
        if s.requests.back() != Some(&line) {
            s.requests.push_back(line);
            if s.requests.len() > REQUESTS_KEPT {
                s.requests.pop_front();
            }
        }
    }

    pub fn latest(&self, after: u64) -> Option<(u64, Vec<Zone>)> {
        let s = self.state.lock().unwrap();
        (s.streaming && s.seq > after && !s.latest.is_empty()).then(|| (s.seq, s.latest.clone()))
    }

    pub fn status(&self) -> Value {
        let s = self.state.lock().unwrap();
        json!({ "active": s.active, "streaming": s.streaming, "received": s.seq, "unreadable": s.unreadable,
                "colour_space": s.colour_space, "cipher": s.cipher, "requests": s.requests, "problem": s.problem })
    }

    /// The area as it stands now, or the stored resource untouched.
    fn live(&self, r: &Value) -> Value {
        let mut r = r.clone();
        if r["id"] == json!(self.cfg.area) {
            if let (Some(live), Some(o)) = (self.area_now().as_object(), r.as_object_mut()) {
                o.extend(live.clone());
            }
        }
        r
    }

    fn area_now(&self) -> Value {
        if self.state.lock().unwrap().active {
            json!({ "status": "active", "active_streamer": { "rid": self.cfg.app_id, "rtype": "auth_v1" } })
        } else {
            json!({ "status": "inactive" })
        }
    }
}

pub struct Server {
    pub shared: Arc<Shared>,
    pub https: SocketAddr,
    pub stream: SocketAddr,
    threads: Vec<std::thread::JoinHandle<()>>,
}

impl Server {
    pub fn start(cfg: Config, emit: Box<dyn Fn(Value) + Send + Sync>) -> Result<Self, String> {
        let taken = |what: &str, e: io::Error| format!("Couldn't open {what}: {e}");
        let tcp = TcpListener::bind((cfg.ip, cfg.https_port)).map_err(|e| taken(&format!("port {}", cfg.https_port), e))?;
        let udp = UdpSocket::bind((cfg.ip, cfg.stream_port)).map_err(|e| taken(&format!("UDP port {}", cfg.stream_port), e))?;
        udp.set_read_timeout(Some(TICK)).map_err(|e| e.to_string())?;
        let (https, stream) = (tcp.local_addr().map_err(|e| e.to_string())?, udp.local_addr().map_err(|e| e.to_string())?);
        let web = web_context(&cfg).map_err(|e| format!("Couldn't use the bridge certificate: {e}"))?;
        let dtls = stream_context(&cfg).map_err(|e| format!("Couldn't set up the colour stream: {e}"))?;
        let shared = Arc::new(Shared {
            cfg, state: Mutex::default(), changed: Condvar::new(), stopping: AtomicBool::new(false),
            connections: AtomicUsize::new(0), emit,
        });
        let spawn = |name: &str, f: Box<dyn FnOnce() + Send>| {
            std::thread::Builder::new().name(name.into()).spawn(f).map_err(|e| e.to_string())
        };
        let (a, b) = (shared.clone(), shared.clone());
        let threads = vec![
            spawn("hue-api", Box::new(move || accept(a, tcp, web)))?,
            spawn("hue-stream", Box::new(move || receive(b, udp, dtls)))?,
        ];
        Ok(Server { shared, https, stream, threads })
    }

    /// Returns once both ports are closed, so they can be opened again.
    pub fn stop(&mut self) {
        self.shared.stopping.store(true, SeqCst);
        self.shared.changed.notify_all();
        let _ = TcpStream::connect_timeout(&self.https, Duration::from_secs(1));
        for t in self.threads.drain(..) {
            let _ = t.join();
        }
        self.shared.set_streaming(false, None);
    }
}

fn web_context(cfg: &Config) -> Result<SslContext, ErrorStack> {
    let mut c = SslContext::builder(SslMethod::tls_server())?;
    c.set_certificate(&*X509::from_pem(cfg.cert_pem.as_bytes())?)?;
    c.set_private_key(&*PKey::private_key_from_pem(cfg.key_pem.as_bytes())?)?;
    c.check_private_key()?;
    Ok(c.build())
}

// The API

fn accept(shared: Arc<Shared>, tcp: TcpListener, ctx: SslContext) {
    for conn in tcp.incoming() {
        if shared.stopping() {
            return;
        }
        let Ok(conn) = conn else {
            std::thread::sleep(TICK);
            continue;
        };
        let ours = conn.peer_addr().is_ok_and(|a| a.ip().to_canonical() == shared.cfg.box_ip);
        if !ours || shared.connections.load(SeqCst) >= MAX_CONNECTIONS {
            continue;
        }
        shared.connections.fetch_add(1, SeqCst);
        let (s, ctx) = (shared.clone(), ctx.clone());
        let made = std::thread::Builder::new().name("hue-api-conn".into()).spawn(move || {
            serve(&s, conn, &ctx);
            s.connections.fetch_sub(1, SeqCst);
        });
        if made.is_err() {
            shared.connections.fetch_sub(1, SeqCst);
        }
    }
}

struct Request {
    method: String,
    path: String,
    key: String,
    body: Vec<u8>,
    close: bool,
}

fn read_request(s: &mut impl Read, held: &mut Vec<u8>) -> Option<Request> {
    let mut chunk = [0u8; 4096];
    let head = loop {
        if let Some(at) = held.windows(4).position(|w| w == b"\r\n\r\n") {
            break at;
        }
        if held.len() > MAX_HEAD {
            return None;
        }
        match s.read(&mut chunk) {
            Ok(n) if n > 0 => held.extend_from_slice(&chunk[..n]),
            _ => return None,
        }
    };
    let text = String::from_utf8_lossy(&held[..head]).into_owned();
    let mut lines = text.split("\r\n");
    let mut first = lines.next()?.split(' ');
    let (method, path) = (first.next()?.to_string(), first.next()?.split('?').next()?.to_string());
    let header = |name: &str| {
        lines.clone().filter_map(|l| l.split_once(':')).find(|(k, _)| k.trim().eq_ignore_ascii_case(name)).map(|(_, v)| v.trim().to_string())
    };
    let length: usize = header("content-length").map_or(Some(0), |v| v.parse().ok()).filter(|n| *n <= MAX_BODY)?;
    let (key, close) = (header("hue-application-key").unwrap_or_default(), header("connection").is_some_and(|c| c.eq_ignore_ascii_case("close")));
    held.drain(..head + 4);
    while held.len() < length {
        match s.read(&mut chunk) {
            Ok(n) if n > 0 => held.extend_from_slice(&chunk[..n]),
            _ => return None,
        }
    }
    Some(Request { method, path, key, body: held.drain(..length).collect(), close })
}

struct Reply {
    status: u16,
    body: Value,
    app_id: bool,
}

fn reply(status: u16, body: Value) -> Reply {
    Reply { status, body, app_id: false }
}

fn refusal(status: u16, why: &str) -> Reply {
    reply(status, json!({ "data": [], "errors": [{ "description": why }] }))
}

fn answer(shared: &Shared, r: &Request) -> Reply {
    let cfg = &shared.cfg;
    let parts: Vec<&str> = r.path.split('/').filter(|p| !p.is_empty()).collect();
    if parts.first() == Some(&"api") && parts.last() == Some(&"config") && parts.len() <= 3 && r.method == "GET" {
        return reply(200, cfg.short.clone());
    }
    if !openssl::memcmp::eq(&digest(&r.key), &digest(&cfg.username)) {
        return refusal(403, "unauthorized");
    }
    match (r.method.as_str(), parts.as_slice()) {
        ("GET", ["auth", "v1"]) => Reply { status: 200, body: json!({}), app_id: true },
        ("GET", ["clip", "v2", "resource", rest @ ..]) if rest.len() <= 2 => {
            let found: Vec<Value> = cfg.resources.iter()
                .filter(|x| rest.first().is_none_or(|t| x["type"] == json!(t)) && rest.get(1).is_none_or(|i| x["id"] == json!(i)))
                .map(|x| shared.live(x)).collect();
            if rest.len() == 2 && found.is_empty() { refusal(404, "Not Found") } else { reply(200, json!({ "errors": [], "data": found })) }
        }
        ("PUT", ["clip", "v2", "resource", kind, id]) => {
            if !cfg.resources.iter().any(|x| x["type"] == json!(kind) && x["id"] == json!(id)) {
                return refusal(404, "Not Found");
            }
            let body: Value = serde_json::from_slice(&r.body).unwrap_or(Value::Null);
            if *id == cfg.area {
                match body["action"].as_str() {
                    Some("start") => shared.set_active(true),
                    Some("stop") => shared.set_active(false),
                    _ => {}
                }
            }
            // Anything else is accepted and ignored: ZMM, not the box, owns the light's settings.
            reply(200, json!({ "data": [{ "rid": id, "rtype": kind }], "errors": [] }))
        }
        _ => refusal(404, "Not Found"),
    }
}

fn digest(s: &str) -> [u8; 32] {
    openssl::sha::sha256(s.as_bytes())
}

fn serve(shared: &Shared, conn: TcpStream, ctx: &SslContext) {
    let _ = conn.set_read_timeout(Some(IDLE));
    let _ = conn.set_write_timeout(Some(HANDSHAKE));
    let _ = conn.set_nodelay(true);
    let made = Ssl::new(ctx).map_err(|e| e.to_string()).and_then(|s| s.accept(conn).map_err(|e| e.to_string()));
    let mut s = match made {
        Ok(s) => s,
        Err(why) => return shared.problem(format!("The box refused ZMM's certificate or encryption: {}", short(&why))),
    };
    let mut held = Vec::new();
    while let Some(r) = read_request(&mut s, &mut held) {
        if shared.stopping() {
            return;
        }
        // The username is a key, so it stays out of what is kept.
        let shown: String = r.path.replace(&shared.cfg.username, "(key)").chars().take(120).collect();
        let events = r.path.trim_end_matches('/') == "/eventstream/clip/v2" && r.method == "GET"
            && openssl::memcmp::eq(&digest(&r.key), &digest(&shared.cfg.username));
        if events {
            shared.asked(format!("GET {shown} 200"));
            let _ = follow(shared, &mut s);
            return;
        }
        let a = answer(shared, &r);
        shared.asked(format!("{} {shown} {}", r.method.chars().take(8).collect::<String>(), a.status));
        let body = a.body.to_string();
        let reason = match a.status { 200 => "OK", 403 => "Forbidden", _ => "Not Found" };
        let app = if a.app_id { format!("hue-application-id: {}\r\n", shared.cfg.app_id) } else { String::new() };
        let head = format!(
            "HTTP/1.1 {} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nCache-Control: no-store\r\n{app}Connection: {}\r\n\r\n",
            a.status, body.len(), if r.close { "close" } else { "keep-alive" });
        if s.write_all((head + &body).as_bytes()).is_err() || r.close {
            break;
        }
    }
    let _ = s.shutdown();
}

/// The box's open connection for news of the area.
fn follow(shared: &Shared, s: &mut impl Write) -> io::Result<()> {
    s.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nTransfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n")?;
    let mut send = |text: &str| {
        s.write_all(format!("{:x}\r\n{text}\r\n", text.len()).as_bytes())?;
        s.flush()
    };
    let mut seen = shared.state.lock().unwrap().changes;
    send(": hi\n\n")?;
    loop {
        let now = {
            let held = shared.state.lock().unwrap();
            let (held, _) = shared.changed.wait_timeout_while(held, EVENT_BEAT, |s| s.changes == seen && !shared.stopping()).unwrap();
            held.changes
        };
        if shared.stopping() {
            return Ok(());
        }
        if now == seen {
            send(": hi\n\n")?;
            continue;
        }
        seen = now;
        let mut area = json!({ "id": shared.cfg.area, "id_v1": "/groups/200", "type": "entertainment_configuration" });
        if let (Some(a), Some(live)) = (area.as_object_mut(), shared.area_now().as_object()) {
            a.extend(live.clone());
        }
        let at = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let event = json!([{ "creationtime": utc(at), "data": [area], "id": event_id(seen, at), "type": "update" }]);
        send(&format!("id: {at}:0\ndata: {event}\n\n"))?;
    }
}

fn event_id(change: u64, at: u64) -> String {
    let h = openssl::sha::sha256(format!("{change}:{at}").as_bytes());
    let x: String = h[..16].iter().map(|b| format!("{b:02x}")).collect();
    format!("{}-{}-4{}-8{}-{}", &x[..8], &x[8..12], &x[13..16], &x[17..20], &x[20..32])
}

fn utc(secs: u64) -> String {
    let (days, s) = ((secs / 86400) as i64 + 719_468, secs % 86400);
    let era = days / 146_097;
    let doe = days - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (d, m) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", s / 3600, s / 60 % 60, s % 60)
}

fn short(why: &str) -> String {
    why.chars().take(160).collect()
}

// The colour stream

fn stream_context(cfg: &Config) -> Result<SslContext, ErrorStack> {
    let mut c = SslContext::builder(SslMethod::dtls_server())?;
    c.set_cipher_list(CIPHERS)?;
    // Older boxes may ask for DTLS 1.0; the shared key protects either.
    c.set_min_proto_version(None)?;
    let (names, key) = ([cfg.app_id.clone(), cfg.username.clone()], cfg.client_key.clone());
    c.set_psk_server_callback(move |_, who, out| {
        let known = who.is_some_and(|w| names.iter().any(|n| n.as_bytes() == w));
        if !known || out.len() < key.len() {
            return Ok(0);
        }
        out[..key.len()].copy_from_slice(&key);
        Ok(key.len())
    });
    Ok(c.build())
}

type First = (SocketAddr, Vec<u8>);

/// One sender's datagrams. A new hello from the box ends this stream and starts
/// the next: a box that restarted never says goodbye.
struct Peer<'a> {
    sock: &'a UdpSocket,
    from: SocketAddr,
    first: Option<Vec<u8>>,
    next: &'a Mutex<Option<First>>,
    open: Arc<AtomicBool>,
}

fn is_hello(d: &[u8]) -> bool {
    // Record type 22 in epoch 0, holding a ClientHello.
    d.len() > 13 && d[0] == 22 && d[3..5] == [0, 0] && d[13] == CLIENT_HELLO
}

impl Read for Peer<'_> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let mut put = |d: &[u8]| {
            let n = d.len().min(out.len());
            out[..n].copy_from_slice(&d[..n]);
            Ok(n)
        };
        if let Some(d) = self.first.take() {
            return put(&d);
        }
        let mut buf = [0u8; 2048];
        // A stranger's packets can't hold this loop past one tick.
        let until = Instant::now() + TICK;
        loop {
            let (n, from) = self.sock.recv_from(&mut buf)?;
            let hello = is_hello(&buf[..n]);
            if from == self.from && !(hello && self.open.load(SeqCst)) {
                return put(&buf[..n]);
            }
            if hello && from.ip() == self.from.ip() {
                *self.next.lock().unwrap() = Some((from, buf[..n].to_vec()));
                return Err(io::ErrorKind::ConnectionReset.into());
            }
            if Instant::now() > until {
                return Err(io::ErrorKind::WouldBlock.into());
            }
        }
    }
}

impl Write for Peer<'_> {
    fn write(&mut self, d: &[u8]) -> io::Result<usize> {
        self.sock.send_to(d, self.from)
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn receive(shared: Arc<Shared>, sock: UdpSocket, ctx: SslContext) {
    let next: Mutex<Option<First>> = Mutex::new(None);
    let mut buf = [0u8; 2048];
    while !shared.stopping() {
        let waiting = next.lock().unwrap().take();
        let (from, first) = match waiting {
            Some(f) => f,
            None => match sock.recv_from(&mut buf) {
                Ok((n, from)) if from.ip().to_canonical() == shared.cfg.box_ip && is_hello(&buf[..n]) => (from, buf[..n].to_vec()),
                Ok(_) => continue,
                Err(e) if matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut) => continue,
                Err(_) => {
                    std::thread::sleep(TICK);
                    continue;
                }
            },
        };
        let open = Arc::new(AtomicBool::new(false));
        let peer = Peer { sock: &sock, from, first: Some(first), next: &next, open: open.clone() };
        match greet(&shared, &ctx, peer) {
            Ok(mut s) => {
                open.store(true, SeqCst);
                shared.set_active(true);
                shared.set_streaming(true, s.ssl().current_cipher().map(|c| c.name().to_string()));
                read_colours(&shared, &mut s);
                // A stream that takes over keeps the area; the colours carry on.
                if next.lock().unwrap().is_none() {
                    shared.set_streaming(false, None);
                    shared.set_active(false);
                }
            }
            Err(None) => {}
            Err(Some(why)) => shared.problem(format!("The colour stream couldn't start: {}", short(&why))),
        }
    }
}

fn greet<'a>(shared: &Shared, ctx: &SslContext, peer: Peer<'a>) -> Result<SslStream<Peer<'a>>, Option<String>> {
    let until = Instant::now() + HANDSHAKE;
    let mut ssl = Ssl::new(ctx).map_err(|e| Some(e.to_string()))?;
    ssl.set_mtu(1400).map_err(|e| Some(e.to_string()))?;
    let mut got = ssl.accept(peer);
    loop {
        match got {
            Ok(s) => return Ok(s),
            Err(HandshakeError::WouldBlock(mid)) => {
                if shared.stopping() || Instant::now() > until {
                    return Err((!shared.stopping()).then(|| "the box stopped answering".into()));
                }
                got = mid.handshake();
            }
            Err(HandshakeError::SetupFailure(e)) => return Err(Some(e.to_string())),
            Err(HandshakeError::Failure(mid)) => {
                // Replaced by a newer hello: not a failure.
                let replaced = mid.error().io_error().is_some_and(|e| e.kind() == io::ErrorKind::ConnectionReset);
                return Err((!replaced).then(|| mid.error().to_string()));
            }
        }
    }
}

fn read_colours(shared: &Shared, s: &mut SslStream<Peer<'_>>) {
    let mut buf = [0u8; 2048];
    let mut heard = Instant::now();
    while !shared.stopping() && heard.elapsed() < SILENCE {
        match s.ssl_read(&mut buf) {
            Ok(n) => {
                heard = Instant::now();
                let mut st = shared.state.lock().unwrap();
                match colour::parse(&buf[..n]) {
                    Some((space, zones)) => {
                        st.seq += 1;
                        st.latest = zones;
                        st.colour_space = Some(space);
                    }
                    None => st.unreadable += 1,
                }
            }
            Err(e) if matches!(e.code(), ErrorCode::WANT_READ | ErrorCode::WANT_WRITE) => {}
            // One bad packet isn't the end of the stream; a goodbye or a new hello is.
            Err(e) if e.code() == ErrorCode::SSL => shared.state.lock().unwrap().unreadable += 1,
            Err(_) => return,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use openssl::ssl::{SslConnector, SslVerifyMode};
    use std::sync::mpsc::{channel, Receiver};

    const KEY: &str = "00112233445566778899aabbccddeeff";
    const AREA: &str = "50b7df8e-0000-4000-8000-ac2318926030";

    fn server(box_ip: &str) -> (Server, Receiver<Value>) {
        let (cert, key) = identity("1c697afffe6813c4").unwrap();
        let cfg = Config::from_json(&json!({
            "ip": "127.0.0.1", "https_port": 0, "stream_port": 0, "box_ip": box_ip,
            "username": "secret-user", "client_key": KEY, "app_id": "app-1", "cert_pem": cert, "key_pem": key,
            "config": { "bridgeid": "1C697AFFFE6813C4" }, "area": AREA,
            "resources": [{ "id": AREA, "type": "entertainment_configuration", "status": "inactive" }, { "id": "b", "type": "bridge" }],
        })).unwrap();
        let (tx, rx) = channel();
        (Server::start(cfg, Box::new(move |e| { let _ = tx.send(e); })).unwrap(), rx)
    }

    fn web(s: &Server) -> SslStream<TcpStream> {
        let mut b = SslConnector::builder(SslMethod::tls()).unwrap();
        b.set_verify(SslVerifyMode::NONE);
        let c = TcpStream::connect(s.https).unwrap();
        c.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        b.build().configure().unwrap().verify_hostname(false).connect("x", c).unwrap()
    }

    fn ask(c: &mut SslStream<TcpStream>, method: &str, path: &str, key: &str, body: &str) -> String {
        c.write_all(format!("{method} {path} HTTP/1.1\r\nHost: x\r\nhue-application-key: {key}\r\nContent-Length: {}\r\n\r\n{body}", body.len()).as_bytes()).unwrap();
        let mut buf = vec![0u8; 8192];
        let n = c.read(&mut buf).unwrap();
        String::from_utf8(buf[..n].to_vec()).unwrap()
    }

    #[test]
    fn certificate_names_its_issuer() {
        let cert = X509::from_pem(identity("1c697afffe6813c4").unwrap().0.as_bytes()).unwrap();
        assert!(cert.verify(&*cert.public_key().unwrap()).unwrap());
        assert_eq!(cert.authority_key_id().unwrap().as_slice(), cert.subject_key_id().unwrap().as_slice());
        assert_eq!(cert.authority_issuer().unwrap().len(), 1);
        assert_eq!(cert.authority_serial().unwrap().to_bn().unwrap().to_vec(), unhex("1c697afffe6813c4").unwrap());
    }

    #[derive(Debug)]
    struct Wire(UdpSocket);
    impl Read for Wire {
        fn read(&mut self, b: &mut [u8]) -> io::Result<usize> { self.0.recv(b) }
    }
    impl Write for Wire {
        fn write(&mut self, b: &[u8]) -> io::Result<usize> { self.0.send(b) }
        fn flush(&mut self) -> io::Result<()> { Ok(()) }
    }

    fn stream(s: &Server, cipher: &str, who: &'static str, key: &str) -> Option<SslStream<Wire>> {
        let sock = UdpSocket::bind("127.0.0.1:0").unwrap();
        sock.connect(s.stream).unwrap();
        sock.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        let mut c = SslContext::builder(SslMethod::dtls_client()).unwrap();
        c.set_cipher_list(&format!("{cipher}:@SECLEVEL=0")).unwrap();
        let key = unhex(key).unwrap();
        c.set_psk_client_callback(move |_, _, id, out| {
            id[..who.len()].copy_from_slice(who.as_bytes());
            id[who.len()] = 0;
            out[..16].copy_from_slice(&key);
            Ok(16)
        });
        let mut ssl = Ssl::new(&c.build()).unwrap();
        ssl.set_mtu(1400).unwrap();
        ssl.connect(Wire(sock)).ok()
    }

    fn colours(n: u16) -> Vec<u8> {
        let mut d = b"HueStream".to_vec();
        d.extend([2, 0, 0, 0, 0, 1, 0]);
        d.extend(AREA.as_bytes());
        for id in 0..7 {
            d.push(id);
            [n, n, 65535].iter().for_each(|v| d.extend(v.to_be_bytes()));
        }
        d
    }

    fn wait(s: &Server, what: &str, ok: impl Fn(&Value) -> bool) -> Value {
        for _ in 0..60 {
            let v = s.shared.status();
            if ok(&v) { return v; }
            std::thread::sleep(Duration::from_millis(50));
        }
        panic!("never {what}: {}", s.shared.status());
    }

    #[test]
    fn answers_the_box_and_nobody_without_the_key() {
        let (mut s, _rx) = server("127.0.0.1");
        let mut c = web(&s);
        assert!(ask(&mut c, "GET", "/api/config", "", "").contains("1C697AFFFE6813C4"));
        assert!(ask(&mut c, "GET", "/auth/v1", "wrong", "").starts_with("HTTP/1.1 403"));
        assert!(ask(&mut c, "GET", "/auth/v1", "secret-user", "").contains("hue-application-id: app-1\r\n"));
        let area = format!("/clip/v2/resource/entertainment_configuration/{AREA}");
        // The body has to be read, or it runs into the next request on this connection.
        assert!(ask(&mut c, "PUT", &area, "secret-user", "{\"action\":\"start\"}").starts_with("HTTP/1.1 200"));
        let list = ask(&mut c, "GET", "/clip/v2/resource/entertainment_configuration", "secret-user", "");
        assert!(list.contains("\"status\":\"active\"") && list.contains("auth_v1") && !list.contains("\"bridge\""), "{list}");
        ask(&mut c, "PUT", &area, "secret-user", "{\"action\":\"stop\"}");
        assert!(ask(&mut c, "GET", &area, "secret-user", "").contains("inactive"));
        assert!(ask(&mut c, "GET", "/api/secret-user/lights", "secret-user", "").starts_with("HTTP/1.1 404"));
        assert!(!s.shared.status().to_string().contains("secret-user"));
        s.stop();
    }

    #[test]
    fn tells_the_box_when_the_area_changes() {
        let (mut s, _rx) = server("127.0.0.1");
        let mut c = web(&s);
        assert!(ask(&mut c, "GET", "/eventstream/clip/v2", "secret-user", "").contains("text/event-stream"));
        s.shared.set_active(true);
        let mut got = String::new();
        let mut buf = [0u8; 4096];
        while !got.contains("\"active\"") {
            let n = c.read(&mut buf).unwrap();
            assert!(n > 0, "{got}");
            got.push_str(std::str::from_utf8(&buf[..n]).unwrap());
        }
        assert!(got.contains("data: [{") && got.contains("entertainment_configuration"), "{got}");
        s.stop();
    }

    #[test]
    fn receives_colours_in_every_encryption_a_box_may_ask_for() {
        for (cipher, who) in [("PSK-AES128-CBC-SHA", "app-1"), ("PSK-AES128-GCM-SHA256", "secret-user")] {
            let (mut s, rx) = server("127.0.0.1");
            let mut c = stream(&s, cipher, who, KEY).expect(cipher);
            for n in 1..=50 {
                c.write_all(&colours(n * 1000)).unwrap();
            }
            c.write_all(b"not colours").unwrap();
            let v = wait(&s, "read them", |v| v["received"] == 50 && v["unreadable"] == 1);
            assert_eq!((&v["cipher"], &v["streaming"], &v["active"]), (&json!(cipher), &json!(true), &json!(true)));
            // Only the newest is kept, and only once.
            let (seq, zones) = s.shared.latest(0).unwrap();
            assert!(zones.len() == 7 && (zones[6].2 - 50000.0 / 65535.0).abs() < 0.001, "{zones:?}");
            assert!(s.shared.latest(seq).is_none());
            c.shutdown().unwrap();
            wait(&s, "ended", |v| v["streaming"] == false && v["active"] == false);
            assert_eq!(rx.try_iter().map(|e| e["on"].clone()).collect::<Vec<_>>(), [true, false]);
            s.stop();
        }
    }

    #[test]
    fn a_restarted_box_takes_over_its_own_stream() {
        let (mut s, rx) = server("127.0.0.1");
        let mut a = stream(&s, "PSK-AES128-CBC-SHA", "app-1", KEY).unwrap();
        a.write_all(&colours(1)).unwrap();
        wait(&s, "started", |v| v["received"] == 1);
        let mut b = stream(&s, "PSK-AES128-CBC-SHA", "app-1", KEY).unwrap();
        b.write_all(&colours(2)).unwrap();
        wait(&s, "carried on", |v| v["received"] == 2 && v["streaming"] == true);
        assert_eq!(rx.try_iter().count(), 1);
        s.stop();
    }

    #[test]
    fn strangers_get_nothing() {
        let (mut s, rx) = server("127.0.0.1");
        assert!(stream(&s, "PSK-AES128-CBC-SHA", "app-1", "ffffffffffffffffffffffffffffffff").is_none());
        assert!(stream(&s, "PSK-AES128-CBC-SHA", "someone", KEY).is_none());
        wait(&s, "said why", |v| v["problem"].is_string());
        assert!(rx.try_iter().all(|e| e["event"] == "problem"));
        s.stop();
        // From any address but the box's: no answer at all.
        let (mut s, _rx) = server("127.0.0.9");
        let mut c = TcpStream::connect(s.https).unwrap();
        c.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        assert!(matches!(c.read(&mut [0u8; 8]), Ok(0) | Err(_)));
        assert!(stream(&s, "PSK-AES128-CBC-SHA", "app-1", KEY).is_none());
        assert_eq!(s.shared.status()["streaming"], false);
        s.stop();
    }

    #[test]
    fn dates() {
        assert_eq!((utc(0), utc(1_798_472_580)), ("1970-01-01T00:00:00Z".into(), "2026-12-28T15:43:00Z".into()));
    }
}

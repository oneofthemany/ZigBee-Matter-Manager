//! The box's HTTPS API, one connection at a time: it can't serve many.

use std::io::Read;
use std::sync::Arc;
use std::time::Duration;

use serde_json::Value;

use crate::tls::{self, BoxVerifier};

const CONNECT: Duration = Duration::from_secs(4);
/// The whole exchange, so a box that trickles its answer can't hold a poll open.
const EXCHANGE: Duration = Duration::from_secs(8);
const MAX_ANSWER: u64 = 512 * 1024;

#[derive(Debug, Clone, PartialEq)]
pub enum Failure {
    /// Nothing usable came back.
    Unreachable(String),
    /// Something answered, but not the box ZMM paired with.
    WrongBox(String),
    Unauthorised,
    /// Not now: pairing before the button is held, or another app streaming.
    InvalidState,
    Refused(String),
}

impl Failure {
    pub fn message(&self) -> String {
        match self {
            Failure::Unreachable(m) | Failure::Refused(m) => m.clone(),
            Failure::WrongBox(why) => format!("Refused to connect: {why}"),
            Failure::Unauthorised => "The box no longer accepts ZMM. Pair it again under Settings, APIs, Hue Sync".into(),
            Failure::InvalidState => "The box can't do that right now".into(),
        }
    }
}

pub struct Client {
    agent: ureq::Agent,
    base: String,
    host: String,
    token: Option<String>,
    verifier: Arc<BoxVerifier>,
}

impl Client {
    pub fn new(
        host: &str,
        port: u16,
        id: Option<String>,
        token: Option<String>,
        root_pem: Option<&str>,
    ) -> Result<Self, String> {
        let (config, verifier) = tls::config(id, root_pem)?;
        let agent = ureq::AgentBuilder::new()
            .tls_config(config)
            .https_only(true)
            // A redirect would carry the token to somewhere unverified.
            .redirects(0)
            .max_idle_connections(1)
            .timeout_connect(CONNECT)
            .timeout(EXCHANGE)
            .build();
        let authority = if host.contains(':') && !host.starts_with('[') { format!("[{host}]") } else { host.into() };
        Ok(Client { agent, base: format!("https://{authority}:{port}/api/v1"), host: host.into(), token, verifier })
    }

    pub fn box_id(&self) -> Option<String> {
        self.verifier.box_id()
    }

    pub fn get(&self, path: &str) -> Result<Value, Failure> {
        self.call("GET", path, None)
    }

    pub fn call(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value, Failure> {
        match self.once(method, path, body) {
            // The box closes idle connections, and ureq won't resend a body by
            // itself. A PUT sets values, so sending it twice is the same.
            Err((_, true)) if method == "PUT" => self.once(method, path, body).map_err(|(f, _)| f),
            other => other.map_err(|(f, _)| f),
        }
    }

    /// The bool: the connection broke, rather than timed out or was refused.
    fn once(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value, (Failure, bool)> {
        let mut request = self.agent.request(method, &format!("{}{path}", self.base));
        if let Some(token) = &self.token {
            request = request.set("Authorization", &format!("Bearer {token}"));
        }
        let sent = match body {
            Some(b) => request.set("Content-Type", "application/json").send_string(&b.to_string()),
            None => request.call(),
        };
        match sent {
            Ok(answer) if answer.status() < 300 => self.parse(answer).map_err(|f| (f, false)),
            Ok(answer) => Err((Failure::Refused(format!("The box answered HTTP {}", answer.status())), false)),
            Err(ureq::Error::Status(status, answer)) => Err((self.refusal(status, answer), false)),
            Err(ureq::Error::Transport(t)) => {
                if let Some(why) = self.verifier.take_refusal() {
                    return Err((Failure::WrongBox(why), false));
                }
                let broke = t.kind() == ureq::ErrorKind::Io && !t.to_string().contains("timed out");
                Err((Failure::Unreachable(format!("No answer from the box at {}", self.host)), broke))
            }
        }
    }

    fn parse(&self, answer: ureq::Response) -> Result<Value, Failure> {
        let mut text = String::new();
        answer
            .into_reader()
            .take(MAX_ANSWER)
            .read_to_string(&mut text)
            .map_err(|_| Failure::Unreachable(format!("The box at {} stopped answering", self.host)))?;
        if text.trim().is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_str(&text).map_err(|_| Failure::Unreachable("The box sent an answer ZMM can't read".into()))
    }

    fn refusal(&self, status: u16, answer: ureq::Response) -> Failure {
        let body = self.parse(answer).unwrap_or(Value::Null);
        match body["code"].as_i64() {
            Some(1..=3) => Failure::Unauthorised,
            Some(16) => Failure::InvalidState,
            _ if status == 401 => Failure::Unauthorised,
            Some(code) => {
                let why: String = body["message"].as_str().unwrap_or("no reason given").chars().take(120).collect();
                Failure::Refused(format!("The box refused: {why} ({code})"))
            }
            None => Failure::Refused(format!("The box answered HTTP {status}")),
        }
    }
}

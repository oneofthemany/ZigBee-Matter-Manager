//! Controller for a Philips Hue Play HDMI Sync Box. See docs/hue-sync.md.
//!
//! One thread per box owns its connection: it polls, sends commands in order and
//! hands Python JSON events. Python never waits on the box.

mod bridge;
mod client;
mod colour;
mod state;
mod tls;

use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use serde_json::{json, Value};

use client::{Client, Failure};

/// Polls missed before the box counts as gone; one lost answer isn't news.
const MISSES: u32 = 2;
const BACKOFF_MAX: Duration = Duration::from_secs(15);
/// A box that has dropped ZMM needs a person, so ask it rarely.
const UNPAIRED_WAIT: Duration = Duration::from_secs(60);
/// Repeats an unchanged state, so "last seen" keeps moving.
const HEARTBEAT: Duration = Duration::from_secs(30);

enum Job {
    Command { id: u64, command: String, value: Value },
    Stop,
}

struct Worker<E: Fn(Value)> {
    client: Client,
    emit: E,
    poll: Duration,
    /// The box's last answer, which commands are worked out from.
    last: Value,
    /// The state event last sent, and when.
    sent: Option<(Value, Instant)>,
    misses: u32,
    offline: Option<Failure>,
}

impl<E: Fn(Value)> Worker<E> {
    fn refresh(&mut self) -> Result<(), Failure> {
        match self.client.get("") {
            Ok(all) if all["execution"].is_object() => {
                let event = json!({ "event": "state", "state": state::readings(&all), "info": state::info(&all) });
                self.last = all;
                self.misses = 0;
                self.offline = None;
                let due = self.sent.as_ref().is_none_or(|(e, at)| *e != event || at.elapsed() >= HEARTBEAT);
                if due {
                    (self.emit)(event.clone());
                    self.sent = Some((event, Instant::now()));
                }
                Ok(())
            }
            Ok(_) => Err(self.missed(Failure::Unreachable("The box sent an answer ZMM can't read".into()))),
            Err(f) => Err(self.missed(f)),
        }
    }

    fn missed(&mut self, failure: Failure) -> Failure {
        self.misses += 1;
        // Only silence can be a hiccup; a refusal is an answer.
        let certain = !matches!(failure, Failure::Unreachable(_)) || self.misses >= MISSES || self.sent.is_none();
        if certain && self.offline.as_ref() != Some(&failure) {
            (self.emit)(json!({ "event": "offline", "error": failure.message() }));
            self.offline = Some(failure.clone());
            self.sent = None;
        }
        failure
    }

    fn wait(&self) -> Duration {
        match &self.offline {
            Some(Failure::Unauthorised | Failure::WrongBox(_)) => UNPAIRED_WAIT,
            Some(_) => (self.poll * self.misses.max(1)).min(BACKOFF_MAX.max(self.poll)),
            None => self.poll,
        }
    }

    fn command(&mut self, command: &str, value: &Value) -> Result<(), String> {
        if self.last.is_null() {
            self.refresh().map_err(|f| f.message())?;
        }
        let body = state::request(command, value, &self.last)?;
        let done = match body {
            Value::Null => Ok(Value::Null),
            body => self.client.call("PUT", "/execution", Some(&body)),
        };
        // Read back either way: a refused command has to show the real value.
        let seen = self.refresh();
        done.map(|_| ()).map_err(|f| match f {
            Failure::InvalidState if seen.is_ok() => {
                state::streaming_elsewhere(&self.last).unwrap_or_else(|| Failure::InvalidState.message())
            }
            f => f.message(),
        })
    }

    fn run(mut self, jobs: Receiver<Job>) {
        let _ = self.refresh();
        let mut next = Instant::now() + self.wait();
        loop {
            match jobs.recv_timeout(next.saturating_duration_since(Instant::now())) {
                Ok(Job::Command { id, command, value }) => {
                    let error = self.command(&command, &value).err();
                    (self.emit)(json!({ "event": "result", "id": id, "error": error }));
                }
                Ok(Job::Stop) | Err(RecvTimeoutError::Disconnected) => return,
                Err(RecvTimeoutError::Timeout) => {
                    let _ = self.refresh();
                }
            }
            next = Instant::now() + self.wait();
        }
    }
}

#[pyclass]
struct SyncBox {
    host: String,
    port: u16,
    id: Option<String>,
    token: Option<String>,
    root_pem: Option<String>,
    /// The connection pairing uses, kept between tries.
    pairing: Mutex<Option<Client>>,
    jobs: Mutex<Option<Sender<Job>>>,
}

impl SyncBox {
    fn client(&self) -> Result<Client, String> {
        Client::new(&self.host, self.port, self.id.clone(), self.token.clone(), self.root_pem.as_deref())
    }

    fn with_client(&self, ask: impl Fn(&Client) -> Result<Value, Failure>) -> Result<Value, String> {
        let mut held = self.pairing.lock().unwrap();
        if held.is_none() {
            *held = Some(self.client()?);
        }
        ask(held.as_ref().unwrap()).map_err(|f| f.message())
    }
}

#[pymethods]
impl SyncBox {
    #[new]
    #[pyo3(signature = (host, port=443, id=None, token=None, root_pem=None))]
    fn new(host: String, port: u16, id: Option<String>, token: Option<String>, root_pem: Option<String>) -> Self {
        SyncBox { host, port, id, token, root_pem, pairing: Mutex::new(None), jobs: Mutex::new(None) }
    }

    // The token stays out of anything Python might log.
    fn __repr__(&self) -> String {
        format!("SyncBox({}:{})", self.host, self.port)
    }

    /// What the box says about itself, as JSON. Needs no pairing. Blocks.
    fn probe(&self, py: Python<'_>) -> PyResult<String> {
        py.detach(|| {
            self.with_client(|c| {
                let device = c.get("/device")?;
                Ok(json!({
                    // The certificate proves this id; the answer's own is a claim.
                    "id": c.box_id(), "name": device["name"], "model": state::model(&device),
                    "api_level": device["apiLevel"],
                }))
            })
        })
        .map(|v| v.to_string())
        .map_err(PyValueError::new_err)
    }

    /// One try at pairing: JSON with `token` and `registration_id`, or None
    /// while the box waits for its button. Blocks.
    fn register(&self, py: Python<'_>, app: &str, instance: &str) -> PyResult<Option<String>> {
        let body = json!({ "appName": app, "instanceName": instance });
        let answer = py.detach(|| {
            self.with_client(|c| match c.call("POST", "/registrations", Some(&body)) {
                Err(Failure::InvalidState) => Ok(Value::Null),
                other => other,
            })
        });
        match answer.map_err(PyValueError::new_err)? {
            Value::Null => Ok(None),
            v if v["accessToken"].as_str().is_some_and(|t| !t.is_empty()) => {
                // Sent as a string or a number, depending on the firmware.
                let id = v["registrationId"].as_str().map_or_else(|| v["registrationId"].to_string(), String::from);
                Ok(Some(json!({ "token": v["accessToken"], "registration_id": id }).to_string()))
            }
            _ => Err(PyValueError::new_err("The box didn't hand over a key")),
        }
    }

    /// The bridge the box uses, as JSON. Blocks.
    fn bridge(&self, py: Python<'_>) -> PyResult<String> {
        py.detach(|| self.with_client(|c| c.get("/hue"))).map(|v| state::bridge(&v).to_string()).map_err(PyValueError::new_err)
    }

    /// Point the box at a bridge; it takes some seconds to change over. Blocks.
    fn use_bridge(&self, py: Python<'_>, id: &str, username: &str, client_key: &str) -> PyResult<()> {
        // The box writes its own bridge id in capitals and refuses values it doesn't like as code 15.
        let body = json!({ "bridgeUniqueId": id.to_ascii_uppercase(), "username": username, "clientKey": client_key.to_ascii_uppercase() });
        py.detach(|| self.with_client(|c| c.call("PUT", "/hue", Some(&body)))).map(|_| ()).map_err(PyValueError::new_err)
    }

    /// Choose the area to sync. Blocks.
    fn use_area(&self, py: Python<'_>, area: &str) -> PyResult<()> {
        let body = json!({ "groupId": area });
        py.detach(|| self.with_client(|c| c.call("PUT", "/hue", Some(&body)))).map(|_| ()).map_err(PyValueError::new_err)
    }

    /// Give up ZMM's own registration. Blocks.
    fn unregister(&self, py: Python<'_>, registration_id: &str) -> PyResult<()> {
        if registration_id.is_empty() || !registration_id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
            return Err(PyValueError::new_err("Not a registration id"));
        }
        let path = format!("/registrations/{registration_id}");
        py.detach(|| self.with_client(|c| c.call("DELETE", &path, None))).map(|_| ()).map_err(PyValueError::new_err)
    }

    /// Follow the box on its own thread. `on_event` gets one JSON string per
    /// event: `state`, `offline`, or the `result` of a command.
    fn start(&self, on_event: Py<PyAny>, poll_s: f64) -> PyResult<()> {
        let poll = Duration::try_from_secs_f64(poll_s).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let mut jobs = self.jobs.lock().unwrap();
        if jobs.is_some() {
            return Err(PyRuntimeError::new_err("already started"));
        }
        let client = self.client().map_err(PyValueError::new_err)?;
        let (tx, rx) = channel();
        let emit = move |event: Value| {
            // Fails only once the event loop has closed, when nobody is listening.
            Python::attach(|py| {
                let _ = on_event.call1(py, (event.to_string(),));
            });
        };
        let worker =
            Worker { client, emit, poll, last: Value::Null, sent: None, misses: 0, offline: None };
        std::thread::Builder::new()
            .name("huesync".into())
            .spawn(move || worker.run(rx))
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        *jobs = Some(tx);
        Ok(())
    }

    /// Queue a command; its `result` event carries `id`. `value` is JSON.
    fn command(&self, id: u64, command: String, value: &str) -> PyResult<()> {
        let value = serde_json::from_str(value).map_err(|e| PyValueError::new_err(e.to_string()))?;
        match self.jobs.lock().unwrap().as_ref().map(|tx| tx.send(Job::Command { id, command, value })) {
            Some(Ok(())) => Ok(()),
            _ => Err(PyRuntimeError::new_err("not running")),
        }
    }

    /// Ends the thread once it finishes what it is doing. Doesn't wait.
    fn stop(&self) {
        if let Some(tx) = self.jobs.lock().unwrap().take() {
            let _ = tx.send(Job::Stop);
        }
    }
}

/// Stands in for a Hue bridge; see bridge.rs. `config` is JSON.
#[pyclass]
struct HueBridge {
    config: String,
    server: Mutex<Option<bridge::Server>>,
}

#[pymethods]
impl HueBridge {
    #[new]
    fn new(config: String) -> Self {
        HueBridge { config, server: Mutex::new(None) }
    }

    // The keys stay out of anything Python might log.
    fn __repr__(&self) -> String {
        "HueBridge()".into()
    }

    /// Opens both ports, or says why it couldn't. `on_event` gets JSON: `stream` or `problem`.
    fn start(&self, on_event: Py<PyAny>) -> PyResult<(u16, u16)> {
        let mut held = self.server.lock().unwrap();
        if held.is_some() {
            return Err(PyRuntimeError::new_err("already started"));
        }
        let value: Value = serde_json::from_str(&self.config).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let cfg = bridge::Config::from_json(&value).map_err(PyValueError::new_err)?;
        let emit = move |event: Value| {
            Python::attach(|py| {
                let _ = on_event.call1(py, (event.to_string(),));
            });
        };
        let server = bridge::Server::start(cfg, Box::new(emit)).map_err(PyValueError::new_err)?;
        let ports = (server.https.port(), server.stream.port());
        *held = Some(server);
        Ok(ports)
    }

    /// Returns once the ports are closed. Blocks.
    fn stop(&self, py: Python<'_>) {
        // Without the interpreter lock: a last event needs it.
        py.detach(|| {
            let server = self.server.lock().unwrap().take();
            if let Some(mut s) = server {
                s.stop();
            }
        });
    }

    /// Colours newer than `after`, as (number, [(channel, brightness, x, y)]), else None.
    fn latest(&self, after: u64) -> Option<(u64, Vec<colour::Zone>)> {
        self.server.lock().unwrap().as_ref()?.shared.latest(after)
    }

    fn status(&self) -> Option<String> {
        Some(self.server.lock().unwrap().as_ref()?.shared.status().to_string())
    }
}

/// (certificate, key), PEM, for a bridge id.
#[pyfunction]
fn bridge_identity(bridge_id: &str) -> PyResult<(String, String)> {
    bridge::identity(bridge_id).map_err(|e| PyRuntimeError::new_err(e.to_string()))
}

#[pymodule]
fn zmm_huesync(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MODES", state::MODES.to_vec())?;
    m.add("INTENSITIES", state::INTENSITIES.to_vec())?;
    m.add_class::<SyncBox>()?;
    m.add_class::<HueBridge>()?;
    m.add_function(wrap_pyfunction!(bridge_identity, m)?)
}

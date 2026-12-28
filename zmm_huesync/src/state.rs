//! The box's answers as ZMM readings, and ZMM commands as requests to the box.

use serde_json::{json, Map, Value};

pub const MODES: [&str; 3] = ["video", "music", "game"];
pub const INTENSITIES: [&str; 4] = ["subtle", "moderate", "high", "intense"];
pub const INPUTS: [&str; 4] = ["input1", "input2", "input3", "input4"];

/// The mode in use, or while light sync is off the one it would resume.
fn sync_mode(execution: &Value) -> Option<&str> {
    ["mode", "lastSyncMode"].iter().filter_map(|k| execution[*k].as_str()).find(|m| MODES.contains(m))
}

/// Only what the box said: a missing value stays out, so it shows as unknown.
/// `/api/v1` also holds the bridge's keys, so nothing is copied wholesale.
pub fn readings(all: &Value) -> Value {
    let execution = &all["execution"];
    let mut out = Map::new();
    if let Some(mode) = execution["mode"].as_str() {
        let on = mode != "powersave";
        out.insert("on".into(), json!(on));
        out.insert("state".into(), json!(if on { "ON" } else { "OFF" }));
    }
    if let Some(active) = execution["syncActive"].as_bool() {
        out.insert("light_sync".into(), json!(if active { "ON" } else { "OFF" }));
    }
    if let Some(mode) = sync_mode(execution) {
        out.insert("mode".into(), json!(mode));
        if let Some(i) = execution[mode]["intensity"].as_str() {
            out.insert("intensity".into(), json!(i));
        }
    }
    if let Some(b) = execution["brightness"].as_f64() {
        let share = (b / 200.0).clamp(0.0, 1.0);
        out.insert("level".into(), json!((share * 100.0).round() as i64));
        out.insert("brightness".into(), json!((share * 254.0).round() as i64));
    }
    if let Some(source) = execution["hdmiSource"].as_str() {
        out.insert("input".into(), json!(source));
        out.insert("input_name".into(), json!(input_name(all, source)));
    }
    Value::Object(out)
}

fn input_name(all: &Value, id: &str) -> String {
    match all["hdmi"][id]["name"].as_str().map(str::trim) {
        Some(name) if !name.is_empty() => name.chars().take(60).collect(),
        _ => format!("HDMI {}", id.trim_start_matches("input")),
    }
}

pub fn info(all: &Value) -> Value {
    let device = &all["device"];
    let inputs: Map<String, Value> = INPUTS
        .iter()
        .filter(|id| all["hdmi"][**id].is_object())
        .map(|id| (id.to_string(), json!(input_name(all, id))))
        .collect();
    json!({ "name": device["name"], "model": model(device), "firmware": device["firmwareVersion"], "inputs": inputs })
}

pub fn model(device: &Value) -> Value {
    match device["deviceType"].as_str() {
        Some("HSB1") => json!("Hue Play HDMI Sync Box"),
        Some("HSB2") => json!("Hue Play HDMI Sync Box 8K"),
        Some("HSB3") => json!("Hue Play HDMI Sync Box 4K"),
        _ => device["deviceType"].clone(),
    }
}

/// Which bridge the box uses. `/hue` holds nothing secret in these fields.
pub fn bridge(hue: &Value) -> Value {
    let areas: Vec<Value> = hue["groups"].as_object().map(|g| g.iter().map(|(id, a)| json!({ "id": id, "name": a["name"] })).collect()).unwrap_or_default();
    json!({ "id": hue["bridgeUniqueId"], "ip": hue["bridgeIpAddress"], "state": hue["connectionState"],
            "area": hue["groupId"], "areas": areas })
}

/// Who else holds the lights, from the box's own list of areas.
pub fn streaming_elsewhere(all: &Value) -> Option<String> {
    let area = all["hue"]["groups"].as_object()?.values().find(|g| g["active"].as_bool() == Some(true))?;
    let short = |v: &Value| v.as_str().filter(|s| !s.is_empty()).map(|s| s.chars().take(60).collect::<String>());
    let owner = short(&area["owner"]).unwrap_or_else(|| "Another app".into());
    Some(match short(&area["name"]) {
        Some(name) => format!("{owner} is already streaming to the lights in {name}. Stop it there first"),
        None => format!("{owner} is already streaming to the lights. Stop it there first"),
    })
}

fn choice<'a>(value: &Value, options: &[&'a str], what: &str) -> Result<&'a str, String> {
    let v = value.as_str().unwrap_or_default().trim().to_ascii_lowercase();
    options.iter().find(|o| **o == v).copied().ok_or_else(|| format!("{what} must be one of {}", options.join(", ")))
}

fn on_off(value: &Value) -> Result<bool, String> {
    match value {
        Value::Bool(b) => Ok(*b),
        Value::Number(n) if n.as_i64() == Some(1) => Ok(true),
        Value::Number(n) if n.as_i64() == Some(0) => Ok(false),
        Value::String(s) if ["on", "true", "1"].contains(&s.to_ascii_lowercase().as_str()) => Ok(true),
        Value::String(s) if ["off", "false", "0"].contains(&s.to_ascii_lowercase().as_str()) => Ok(false),
        _ => Err("Light sync must be ON or OFF".into()),
    }
}

/// The body to PUT to `/execution`, or null when there is nothing to change.
/// `all` is the box's latest answer.
pub fn request(command: &str, value: &Value, all: &Value) -> Result<Value, String> {
    let execution = &all["execution"];
    let on = execution["mode"].as_str().map(|m| m != "powersave");
    let mode = sync_mode(execution).unwrap_or("video");
    match command {
        "on" if on == Some(true) => Ok(Value::Null),
        // Awake without taking the lights.
        "on" => Ok(json!({ "mode": "passthrough" })),
        "off" => Ok(json!({ "mode": "powersave" })),
        "toggle" => match on {
            Some(on) => Ok(json!({ "mode": if on { "powersave" } else { "passthrough" } })),
            None => Err("The box hasn't said whether it is on".into()),
        },
        "light_sync" => Ok(match on_off(value)? {
            // Only a mode wakes a box that is off.
            true if on == Some(false) => json!({ "mode": mode }),
            active => json!({ "syncActive": active }),
        }),
        "mode" => Ok(json!({ "mode": choice(value, &MODES, "Mode")? })),
        // Set on the mode itself, so changing it doesn't start light sync.
        "intensity" => {
            let intensity = choice(value, &INTENSITIES, "Intensity")?;
            Ok(json!({ mode: { "intensity": intensity } }))
        }
        "brightness" => {
            let n = value.as_f64().or_else(|| value.as_str().and_then(|s| s.trim().parse().ok()));
            match n.filter(|n| n.is_finite()) {
                Some(n) => Ok(json!({ "brightness": (n.clamp(0.0, 100.0) * 2.0).round() as i64 })),
                None => Err("Brightness must be a number from 0 to 100".into()),
            }
        }
        "input" => Ok(json!({ "hdmiSource": choice(value, &INPUTS, "Input")? })),
        other => Err(format!("A sync box has no '{other}'")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(mode: &str, active: bool) -> Value {
        json!({
            "device": { "name": "TV", "deviceType": "HSB1", "firmwareVersion": "3.6.0" },
            "execution": { "mode": mode, "lastSyncMode": "game", "syncActive": active, "hdmiSource": "input2",
                "brightness": 150, "video": { "intensity": "high" }, "game": { "intensity": "subtle" } },
            "hdmi": { "input1": { "name": "Player" }, "input2": { "name": " " } },
            "hue": { "username": "SECRET", "clientKey": "SECRET" }
        })
    }

    #[test]
    fn readings_follow_the_box() {
        let r = readings(&answer("video", true));
        assert_eq!(r, json!({ "on": true, "state": "ON", "light_sync": "ON", "mode": "video", "intensity": "high",
            "level": 75, "brightness": 191, "input": "input2", "input_name": "HDMI 2" }));
        let idle = readings(&answer("passthrough", false));
        assert_eq!((&idle["mode"], &idle["intensity"], &idle["state"]), (&json!("game"), &json!("subtle"), &json!("ON")));
        assert_eq!(readings(&answer("powersave", false))["state"], "OFF");
    }

    #[test]
    fn unknown_stays_unknown() {
        assert_eq!(readings(&json!({ "execution": {} })), json!({}));
        assert_eq!(readings(&Value::Null), json!({}));
    }

    #[test]
    fn the_bridge_keys_never_leave() {
        let a = answer("video", true);
        assert!(!format!("{}{}", readings(&a), info(&a)).contains("SECRET"));
    }

    #[test]
    fn requests_match_the_box_api() {
        let (awake, asleep) = (answer("passthrough", false), answer("powersave", false));
        let ask = |c: &str, v: Value, a: &Value| request(c, &v, a);
        assert_eq!(ask("on", Value::Null, &asleep), Ok(json!({ "mode": "passthrough" })));
        assert_eq!(ask("on", Value::Null, &awake), Ok(Value::Null));
        assert_eq!(ask("toggle", Value::Null, &awake), Ok(json!({ "mode": "powersave" })));
        assert_eq!(ask("light_sync", json!("ON"), &awake), Ok(json!({ "syncActive": true })));
        assert_eq!(ask("light_sync", json!("ON"), &asleep), Ok(json!({ "mode": "game" })));
        assert_eq!(ask("light_sync", json!(false), &awake), Ok(json!({ "syncActive": false })));
        assert_eq!(ask("intensity", json!("High"), &awake), Ok(json!({ "game": { "intensity": "high" } })));
        assert_eq!(ask("brightness", json!("37"), &awake), Ok(json!({ "brightness": 74 })));
        assert_eq!(ask("brightness", json!(400), &awake), Ok(json!({ "brightness": 200 })));
        assert_eq!(ask("input", json!("input3"), &awake), Ok(json!({ "hdmiSource": "input3" })));
        for (c, v) in [("mode", json!("powersave")), ("input", json!("input9")), ("brightness", json!("x")),
            ("brightness", json!("NaN")), ("light_sync", json!("maybe")), ("reboot", Value::Null)] {
            assert!(ask(c, v, &awake).is_err(), "{c}");
        }
    }

    #[test]
    fn says_who_is_streaming() {
        let a = json!({ "hue": { "groups": { "a": { "name": "Den", "active": false },
            "b": { "name": "Lounge", "active": true, "owner": "Hue Sync PC" } } } });
        assert_eq!(streaming_elsewhere(&a).unwrap(),
            "Hue Sync PC is already streaming to the lights in Lounge. Stop it there first");
        assert_eq!(streaming_elsewhere(&json!({ "hue": { "groups": {} } })), None);
    }
}

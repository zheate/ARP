// Consume the whole frame before looking up the request ID: a response may
// arrive after a timeout, and its binary tail must never become the next line.
use serde_json::Value;
use std::io::{self, Read};

pub fn read_columns(reader: &mut impl Read, response: &mut Value) -> io::Result<()> {
    let Some(meta) = response.get("spectrumF64LE") else {
        return Ok(());
    };
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "invalid spectrum frame");
    let count = meta
        .get("count")
        .and_then(Value::as_u64)
        .filter(|n| (1024..=1_048_576).contains(n))
        .ok_or_else(invalid)? as usize;
    let grid = meta
        .get("grid")
        .and_then(Value::as_bool)
        .ok_or_else(invalid)?;
    let columns = response
        .pointer_mut("/result/measurements/spectrum")
        .and_then(Value::as_object_mut)
        .ok_or_else(invalid)?;
    if columns.contains_key("intensity") || columns.contains_key("wavelengthNm") {
        return Err(invalid());
    }
    let mut bytes = vec![0u8; count * 8];
    for key in ["intensity", "wavelengthNm"]
        .into_iter()
        .take(if grid { 2 } else { 1 })
    {
        reader.read_exact(&mut bytes)?;
        // Nonfinite values become null and are rejected by the same column
        // validation as JSON frames, without losing synchronization.
        let samples = bytes
            .chunks_exact(8)
            .map(|chunk| Value::from(f64::from_le_bytes(chunk.try_into().unwrap())))
            .collect();
        columns.insert(key.into(), Value::Array(samples));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn header(grid: bool) -> Value {
        json!({"spectrumF64LE":{"count":1024,"grid":grid},
            "result":{"measurements":{"spectrum":{"gridRevision":4}}}})
    }

    #[test]
    fn exact_columns_and_next_response() {
        for grid in [false, true] {
            let mut response = header(grid);
            let values: Vec<_> = (0..if grid { 2048 } else { 1024 })
                .map(|i| if i == 0 { -0.0 } else { i as f64 / 7.0 })
                .collect();
            let mut bytes: Vec<u8> = values.iter().flat_map(|v| v.to_le_bytes()).collect();
            bytes.extend_from_slice(b"next\n");
            let mut input = bytes.as_slice();
            read_columns(&mut input, &mut response).unwrap();
            assert_eq!(input, b"next\n");
            let cols = &response["result"]["measurements"]["spectrum"];
            assert_eq!(cols.get("wavelengthNm").is_some(), grid);
            for (i, value) in values.iter().enumerate() {
                let key = if i < 1024 {
                    "intensity"
                } else {
                    "wavelengthNm"
                };
                assert_eq!(
                    cols[key][i % 1024].as_f64().unwrap().to_bits(),
                    value.to_bits()
                );
            }
        }
    }

    #[test]
    fn nonfinite_sample_rejects_only_one_complete_frame() {
        let mut response = header(false);
        let mut bytes = f64::NAN.to_le_bytes().repeat(1024);
        bytes.extend_from_slice(b"next\n");
        let mut input = bytes.as_slice();
        read_columns(&mut input, &mut response).unwrap();
        assert_eq!(input, b"next\n");
        let error = crate::validate_columnar_spectrum(&response["result"]).unwrap_err();
        assert!(!crate::should_reset_bridge(&Err(error)));
    }

    #[test]
    fn truncated_or_oversized_frame_is_fatal() {
        assert!(read_columns(&mut &b""[..], &mut header(true)).is_err());
        let mut oversized = header(false);
        oversized["spectrumF64LE"]["count"] = json!(1_048_577);
        assert_eq!(
            read_columns(&mut &b""[..], &mut oversized)
                .unwrap_err()
                .kind(),
            io::ErrorKind::InvalidData
        );
    }
}

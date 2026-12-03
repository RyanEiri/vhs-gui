//! Shadow lift for typed time ranges.
//!
//! A very dark shot can hold detail that the film-wide crush buries: on Philadelphia a graffiti
//! message on the elevator door sits at luma 22-30, only a few levels above the door itself, and
//! Soft knee pushes the whole shot to near black. A curve gentle enough for the rest of the film
//! cannot recover it, so the user types a start and end time and those frames get a linear luma
//! stretch from [`BLACK_POINT`] instead of the crush and brightness. Everything outside the ranges
//! is untouched.
//!
//! This module is pure: time parsing, validation, the ffmpeg filter text, the resume fingerprint
//! line and which segments a change to the ranges invalidates. `plan` puts the filters into the
//! pre-filter chain and `engine` re-renders only the affected segments.

use serde::{Deserialize, Serialize};

/// Luma that stays at the bottom of the legal range; the stretch starts here. Below the shot's
/// darkest content (the graffiti shot's door is at 22 and above), so the black stays black.
pub const BLACK_POINT: u32 = 20;
/// The strength Ryan picked from the Philadelphia gain test (gains 3 to 6): writing clearly
/// readable, door still a dark grey.
pub const DEFAULT_GAIN: f64 = 4.0;
pub const MIN_GAIN: f64 = 1.0;
pub const MAX_GAIN: f64 = 8.0;

/// A stretch applied to the frames from `start` to `end`, in seconds from the start of the file
/// (the clock mpv shows). `gain` multiplies the distance above [`BLACK_POINT`].
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct LiftRange {
    pub start: f64,
    pub end: f64,
    pub gain: f64,
}

impl LiftRange {
    pub fn new(start: f64, end: f64, gain: f64) -> Self {
        Self { start, end, gain }
    }
}

/// `4:57`, `1:02:03.5` or `297` as seconds. Only the last part may have decimals; minutes and
/// seconds stay under 60 once there is a colon. Kdenlive's `seconds:frames` is not accepted: it
/// reads the same as minutes:seconds and was misread once.
pub fn parse_time(text: &str) -> Result<f64, String> {
    let t = text.trim();
    let bad = || format!("'{t}' is not a time; type it like 4:57, 1:02:03 or 297");
    if t.is_empty() {
        return Err("type a time like 4:57".into());
    }
    let parts: Vec<&str> = t.split(':').collect();
    if parts.len() > 3 {
        return Err(bad());
    }
    let last = parts.len() - 1;
    let mut secs = 0.0_f64;
    for (i, part) in parts.iter().enumerate() {
        let digits = |p: &str| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit());
        let value = if i == last {
            // Seconds may have decimals; nothing else (no sign, exponent, inf or nan).
            if !part.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
                return Err(bad());
            }
            part.parse::<f64>().map_err(|_| bad())?
        } else {
            if !digits(part) {
                return Err(bad());
            }
            part.parse::<f64>().map_err(|_| bad())?
        };
        // After the first part, every part is minutes or seconds and stays under 60.
        if i > 0 && value >= 60.0 {
            return Err(format!("'{t}': minutes and seconds go up to 59"));
        }
        secs = secs * 60.0 + value;
    }
    Ok(secs)
}

/// `4:56` or `1:02:03`, with `.5` style decimals only when the time has them.
pub fn format_time(secs: f64) -> String {
    let ms = (secs.max(0.0) * 1000.0).round() as u64;
    let (whole, rem) = (ms / 1000, ms % 1000);
    let (h, m, s) = (whole / 3600, whole / 60 % 60, whole % 60);
    let frac = if rem > 0 {
        format!(".{rem:03}").trim_end_matches('0').to_string()
    } else {
        String::new()
    };
    if h > 0 {
        format!("{h}:{m:02}:{s:02}{frac}")
    } else {
        format!("{m}:{s:02}{frac}")
    }
}

/// Every range must lie inside the file, run forwards, use a sane gain and not overlap another.
pub fn validate(ranges: &[LiftRange], duration: f64) -> Result<(), String> {
    for r in ranges {
        let shown = format!("{}-{}", format_time(r.start), format_time(r.end));
        if !(MIN_GAIN..=MAX_GAIN).contains(&r.gain) {
            return Err(format!(
                "{shown}: strength must be between {MIN_GAIN} and {MAX_GAIN}"
            ));
        }
        if !r.start.is_finite() || !r.end.is_finite() || r.start < 0.0 {
            return Err(format!("{shown}: the start can't be before 0:00"));
        }
        if r.end <= r.start {
            return Err(format!("{shown}: the start must be before the end"));
        }
        if r.end > duration {
            return Err(format!(
                "{shown}: the range ends after the end of the file ({})",
                format_time(duration)
            ));
        }
    }
    let mut sorted: Vec<&LiftRange> = ranges.iter().collect();
    sorted.sort_by(|a, b| a.start.total_cmp(&b.start));
    if let Some(w) = sorted.windows(2).find(|w| w[1].start < w[0].end) {
        return Err(format!(
            "{}-{} and {}-{} overlap",
            format_time(w[0].start),
            format_time(w[0].end),
            format_time(w[1].start),
            format_time(w[1].end)
        ));
    }
    Ok(())
}

/// The ffmpeg `enable` expression that is non-zero inside any of `ranges`, whose times are shifted
/// by `origin` (the timestamp of the source's first frame; extraction keeps source timestamps).
pub fn inside(ranges: &[LiftRange], origin: f64) -> String {
    ranges
        .iter()
        .map(|r| format!("gte(t,{:.3})*lt(t,{:.3})", origin + r.start, origin + r.end))
        .collect::<Vec<_>>()
        .join("+")
}

/// The stretch filter for one range.
pub fn lift_filter(range: &LiftRange, origin: f64) -> String {
    format!(
        "lutyuv=y='clip((val-{BLACK_POINT})*{}+16,16,235)':enable='{}'",
        range.gain,
        inside(&[*range], origin)
    )
}

/// Slack for a range that ends on a segment boundary; more than the boundary shift, less than a frame.
const EDGE: f64 = 0.001;

/// The ranges that touch the segment `[lo, hi)` (source timestamps), in order.
pub fn overlapping(ranges: &[LiftRange], origin: f64, lo: f64, hi: f64) -> Vec<LiftRange> {
    ranges
        .iter()
        // A segment's `lo` sits a hair before its nominal boundary (`plan::BOUNDARY_SHIFT`), so a
        // range that ends on the boundary must not count as touching the next segment.
        .filter(|r| origin + r.start < hi && origin + r.end > lo + EDGE)
        .copied()
        .collect()
}

/// A range as written in the fingerprint; also what two ranges are compared by, so a value that
/// prints the same is the same.
fn key(r: &LiftRange) -> String {
    format!("{:.3}-{:.3}@{}", r.start, r.end, r.gain)
}

/// The `LIFT=` line for `run_config.txt`; `None` for no ranges, so a job without any writes the
/// same fingerprint as before this feature existed.
pub fn fingerprint_line(ranges: &[LiftRange]) -> Option<String> {
    if ranges.is_empty() {
        return None;
    }
    let keys: Vec<String> = ranges.iter().map(key).collect();
    Some(format!("LIFT={}", keys.join(";")))
}

/// The ranges recorded in a saved `run_config.txt`: none without a `LIFT=` line, and `None` when
/// the line is damaged, so the caller refuses to guess which segments it covered.
pub fn from_fingerprint(config: &str) -> Option<Vec<LiftRange>> {
    let Some(list) = config.lines().find_map(|l| l.strip_prefix("LIFT=")) else {
        return Some(Vec::new());
    };
    list.split(';')
        .map(|item| {
            let (span, gain) = item.split_once('@')?;
            let (start, end) = span.split_once('-')?;
            Some(LiftRange::new(
                start.parse().ok()?,
                end.parse().ok()?,
                gain.parse().ok()?,
            ))
        })
        .collect()
}

/// Segments whose frames differ between two sets of ranges: those touched, by the same test the
/// filter uses (`overlapping` against each segment's real window), by a range that is in one set
/// but not the other.
pub fn affected_segments(
    old: &[LiftRange],
    new: &[LiftRange],
    segment_secs: u32,
    origin: f64,
) -> Vec<u64> {
    let (old_keys, new_keys): (Vec<String>, Vec<String>) =
        (old.iter().map(key).collect(), new.iter().map(key).collect());
    let len = f64::from(segment_secs.max(1));
    let mut out: Vec<u64> = Vec::new();
    let changed = old
        .iter()
        .filter(|r| !new_keys.contains(&key(r)))
        .chain(new.iter().filter(|r| !old_keys.contains(&key(r))));
    for r in changed {
        // The segments around the range's own, then the real test on each one's window.
        let first = ((r.start / len).floor().max(0.0) as u64).saturating_sub(1);
        let last = (r.end / len).floor().max(0.0) as u64 + 1;
        for i in first..=last {
            let w = super::plan::segment_window(i, segment_secs, origin, 0.0);
            if !overlapping(&[*r], origin, w.lo, w.hi).is_empty() {
                out.push(i);
            }
        }
    }
    out.sort_unstable();
    out.dedup();
    out
}

/// What to tell the user when finished segments are about to be redone because the ranges changed.
/// `segments` are the 0-based `seg_NNN` numbers; the message uses the progress display's 1-based
/// "segment N". `None` when nothing is redone.
pub fn redo_message(segments: &[u64]) -> Option<String> {
    let mut nums: Vec<u64> = segments.iter().map(|i| i + 1).collect();
    nums.sort_unstable();
    nums.dedup();
    let list = match nums.as_slice() {
        [] => return None,
        [one] => format!("segment {one}"),
        [first, .., last] if nums.len() > 6 => {
            format!("{} segments ({first} to {last})", nums.len())
        }
        [first, .., last] if (last - first) as usize == nums.len() - 1 => {
            format!("segments {first} to {last}")
        }
        many => {
            let shown: Vec<String> = many.iter().map(u64::to_string).collect();
            format!("segments {}", shown.join(", "))
        }
    };
    Some(format!(
        "shadow lift ranges changed: re-rendering {list}, the rest is kept"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    const R: LiftRange = LiftRange {
        start: 296.0,
        end: 299.0,
        gain: 4.0,
    };

    #[test]
    fn times_parse_as_seconds_minutes_or_hours() {
        assert_eq!(parse_time("297"), Ok(297.0));
        assert_eq!(parse_time("4:57"), Ok(297.0));
        assert_eq!(parse_time(" 4:57 "), Ok(297.0));
        assert_eq!(parse_time("1:02:03"), Ok(3723.0));
        assert_eq!(parse_time("4:57.5"), Ok(297.5));
        assert_eq!(parse_time("0:05"), Ok(5.0));
        assert_eq!(parse_time("12.25"), Ok(12.25));
    }

    #[test]
    fn bad_times_are_refused_with_a_reason() {
        for bad in [
            "", " ", "abc", "4:", ":57", "4:60", "1:60:00", "1:2:3:4", "-5", "4:-5", "1e3", "inf",
            "nan", "4.5:10", "4::57", "+5",
        ] {
            assert!(parse_time(bad).is_err(), "{bad:?} should not parse");
        }
    }

    #[test]
    fn times_are_shown_the_way_they_are_typed() {
        assert_eq!(format_time(297.0), "4:57");
        assert_eq!(format_time(5.0), "0:05");
        assert_eq!(format_time(3723.0), "1:02:03");
        assert_eq!(format_time(297.5), "4:57.5");
        for t in [0.0, 59.0, 297.0, 3723.0, 297.5] {
            assert_eq!(parse_time(&format_time(t)), Ok(t));
        }
    }

    #[test]
    fn validation_checks_order_bounds_gain_and_overlap() {
        assert!(validate(&[R], 7525.0).is_ok());
        assert!(validate(&[], 7525.0).is_ok());
        let bad = |r: LiftRange| validate(&[r], 7525.0).unwrap_err();
        assert!(bad(LiftRange::new(299.0, 296.0, 4.0)).contains("before"));
        assert!(bad(LiftRange::new(299.0, 299.0, 4.0)).contains("before"));
        assert!(bad(LiftRange::new(-1.0, 3.0, 4.0)).contains("start"));
        assert!(bad(LiftRange::new(7500.0, 7600.0, 4.0)).contains("ends after"));
        assert!(bad(LiftRange::new(1.0, 2.0, 0.5)).contains("strength"));
        assert!(bad(LiftRange::new(1.0, 2.0, 9.0)).contains("strength"));
        assert!(bad(LiftRange::new(1.0, 2.0, f64::NAN)).contains("strength"));
        let two = [R, LiftRange::new(298.0, 301.0, 4.0)];
        assert!(validate(&two, 7525.0).unwrap_err().contains("overlap"));
        // Touching is fine.
        let touching = [R, LiftRange::new(299.0, 301.0, 5.0)];
        assert!(validate(&touching, 7525.0).is_ok());
    }

    #[test]
    fn the_enable_expression_is_shifted_by_the_first_frame_time_and_summed() {
        assert_eq!(inside(&[R], 0.0), "gte(t,296.000)*lt(t,299.000)");
        assert_eq!(inside(&[R], 0.021), "gte(t,296.021)*lt(t,299.021)");
        let two = [R, LiftRange::new(400.0, 401.5, 5.0)];
        assert_eq!(
            inside(&two, 0.0),
            "gte(t,296.000)*lt(t,299.000)+gte(t,400.000)*lt(t,401.500)"
        );
    }

    #[test]
    fn the_lift_is_a_stretch_from_the_black_point_limited_to_the_legal_range() {
        assert_eq!(
            lift_filter(&R, 0.0),
            "lutyuv=y='clip((val-20)*4+16,16,235)':enable='gte(t,296.000)*lt(t,299.000)'"
        );
        let fractional = LiftRange::new(1.0, 2.0, 4.5);
        assert!(lift_filter(&fractional, 0.0).contains("(val-20)*4.5+16"));
    }

    #[test]
    fn only_ranges_that_touch_the_segment_are_returned() {
        let rs = [R, LiftRange::new(400.0, 401.0, 4.0)];
        // Segment 9 is 270..300 s.
        assert_eq!(overlapping(&rs, 0.0, 270.0, 300.0), vec![R]);
        assert!(overlapping(&rs, 0.0, 300.0, 330.0).is_empty());
        assert!(overlapping(&rs, 0.0, 240.0, 270.0).is_empty());
        // A range spanning a boundary belongs to both segments.
        let span = [LiftRange::new(295.0, 305.0, 4.0)];
        assert_eq!(overlapping(&span, 0.0, 270.0, 300.0).len(), 1);
        assert_eq!(overlapping(&span, 0.0, 300.0, 330.0).len(), 1);
        // The shift moves the match.
        assert!(overlapping(&[R], 10.0, 270.0, 300.0).is_empty());
    }

    #[test]
    fn the_fingerprint_line_is_absent_without_ranges_and_round_trips() {
        assert_eq!(fingerprint_line(&[]), None);
        let rs = [R, LiftRange::new(400.0, 401.5, 5.0)];
        let line = fingerprint_line(&rs).unwrap();
        assert_eq!(line, "LIFT=296.000-299.000@4;400.000-401.500@5");
        let config = format!("SCRIPT=vhs_upscale.sh\nCRF=21\n{line}\nPRESET=veryfast");
        assert_eq!(from_fingerprint(&config), Some(rs.to_vec()));
        assert_eq!(
            from_fingerprint("SCRIPT=vhs_upscale.sh\nCRF=21"),
            Some(vec![])
        );
        // A damaged line is not read as fewer ranges.
        for bad in [
            "LIFT=296.000-299.000@",
            "LIFT=296.000@4",
            "LIFT=a-b@4",
            "LIFT=296.000-299.000@4;",
        ] {
            assert_eq!(from_fingerprint(bad), None, "{bad}");
        }
    }

    #[test]
    fn the_redo_message_names_segments_the_way_the_progress_display_numbers_them() {
        assert_eq!(redo_message(&[]), None);
        // seg_009 is "segment 10" in the progress display.
        assert_eq!(
            redo_message(&[9]).unwrap(),
            "shadow lift ranges changed: re-rendering segment 10, the rest is kept"
        );
        assert!(
            redo_message(&[9, 10])
                .unwrap()
                .contains("segments 10 to 11")
        );
        assert!(redo_message(&[9, 12]).unwrap().contains("segments 10, 13"));
        assert!(
            redo_message(&(0..8).collect::<Vec<_>>())
                .unwrap()
                .contains("8 segments (1 to 8)")
        );
    }

    #[test]
    fn a_changed_range_invalidates_only_the_segments_it_touches() {
        // Added: only segment 9 (270..300).
        assert_eq!(affected_segments(&[], &[R], 30, 0.0), vec![9]);
        // Removed: the same.
        assert_eq!(affected_segments(&[R], &[], 30, 0.0), vec![9]);
        // Unchanged: nothing.
        assert!(affected_segments(&[R], &[R], 30, 0.0).is_empty());
        // A range spanning a boundary affects both sides.
        let span = LiftRange::new(295.0, 305.0, 4.0);
        assert_eq!(affected_segments(&[], &[span], 30, 0.0), vec![9, 10]);
        // A range ending exactly on a boundary does not reach the next segment.
        let exact = LiftRange::new(280.0, 300.0, 4.0);
        assert_eq!(affected_segments(&[], &[exact], 30, 0.0), vec![9]);
        // A changed gain re-renders; the other, unchanged range is left alone.
        let other = LiftRange::new(400.0, 401.0, 4.0);
        let stronger = LiftRange::new(296.0, 299.0, 5.0);
        assert_eq!(
            affected_segments(&[R, other], &[stronger, other], 30, 0.0),
            vec![9]
        );
        // Other segment lengths.
        assert_eq!(affected_segments(&[], &[R], 60, 0.0), vec![4]);
        // The same segments the filter treats as touched, for a source that starts at 0.021 s:
        // a range starting just after a boundary is in the next segment, not the previous one.
        let late = LiftRange::new(299.9996, 301.0, 4.0);
        assert_eq!(affected_segments(&[], &[late], 30, 0.021), vec![10]);
        assert_eq!(affected_segments(&[], &[late], 30, 0.0), vec![10]);
        // Starting a hair earlier it is still inside segment 9's window, so both are redone.
        let early = LiftRange::new(299.999, 301.0, 4.0);
        assert_eq!(affected_segments(&[], &[early], 30, 0.021), vec![9, 10]);
    }
}

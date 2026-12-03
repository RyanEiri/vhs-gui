//! The "Shadow Lift Ranges" panel under a file's row: the user types a start and end time for each
//! very dark stretch, and the upscale brightens just those frames (see [`crate::upscale::lift`]).
//!
//! The ranges are kept per file and saved with the settings, because a resumed upscale must be
//! started with the same set: leaving a range out would re-render the segments it touched.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use crate::icons;
use crate::theme;
use crate::upscale::lift::{self, DEFAULT_GAIN, LiftRange, MAX_GAIN, MIN_GAIN};

/// One row as typed: the two times are text until they parse.
#[derive(Clone, Debug, PartialEq)]
struct Row {
    start: String,
    end: String,
    gain: f64,
}

impl Row {
    fn blank() -> Self {
        Self {
            start: String::new(),
            end: String::new(),
            gain: DEFAULT_GAIN,
        }
    }

    fn from_range(r: &LiftRange) -> Self {
        Self {
            start: lift::format_time(r.start),
            end: lift::format_time(r.end),
            gain: r.gain,
        }
    }

    /// `None` for a row left empty, which is ignored; otherwise the range or what is wrong.
    fn parsed(&self) -> Option<Result<LiftRange, String>> {
        if self.start.trim().is_empty() && self.end.trim().is_empty() {
            return None;
        }
        let parse =
            |what: &str, text: &str| lift::parse_time(text).map_err(|e| format!("{what}: {e}"));
        let range = parse("start", &self.start).and_then(|start| {
            let end = parse("end", &self.end)?;
            // One decimal, like the control shows: a drag must not leave 4.000000000000001, which
            // would count as a changed range.
            let r = LiftRange::new(start, end, (self.gain * 10.0).round() / 10.0);
            lift::validate(&[r], f64::INFINITY)?;
            Ok(r)
        });
        Some(range)
    }
}

#[derive(Default)]
pub struct ShadowLift {
    files: BTreeMap<PathBuf, Vec<Row>>,
    /// Set when the ranges changed, so the app saves the settings.
    changed: bool,
}

impl ShadowLift {
    pub fn from_saved(saved: &BTreeMap<String, Vec<LiftRange>>) -> Self {
        let files = saved
            .iter()
            .filter(|(_, ranges)| !ranges.is_empty())
            .map(|(path, ranges)| {
                (
                    PathBuf::from(path),
                    ranges.iter().map(Row::from_range).collect(),
                )
            })
            .collect();
        Self {
            files,
            changed: false,
        }
    }

    /// What to save: the complete, valid ranges of each file. A half-typed row is not saved.
    pub fn to_saved(&self) -> BTreeMap<String, Vec<LiftRange>> {
        self.files
            .iter()
            .filter_map(|(path, rows)| {
                let ranges: Vec<LiftRange> = rows
                    .iter()
                    .filter_map(Row::parsed)
                    .filter_map(Result::ok)
                    .collect();
                (!ranges.is_empty()).then(|| (path.to_string_lossy().into_owned(), ranges))
            })
            .collect()
    }

    /// The ranges to upscale `path` with, sorted. An unreadable row or an overlap is an error, so
    /// a typo can never start a job that quietly leaves a range out.
    pub fn ranges_for(&self, path: &Path) -> Result<Vec<LiftRange>, String> {
        let Some(rows) = self.files.get(path) else {
            return Ok(Vec::new());
        };
        let mut ranges = Vec::new();
        for row in rows {
            match row.parsed() {
                None => {}
                Some(Ok(r)) => ranges.push(r),
                Some(Err(e)) => return Err(format!("Shadow lift: {e}")),
            }
        }
        ranges.sort_by(|a, b| a.start.total_cmp(&b.start));
        lift::validate(&ranges, f64::INFINITY).map_err(|e| format!("Shadow lift: {e}"))?;
        Ok(ranges)
    }

    /// True once after the ranges changed.
    pub fn take_changed(&mut self) -> bool {
        std::mem::take(&mut self.changed)
    }

    /// The inline panel: one row per range and an Add button. Returns true when Back was pressed.
    pub fn show_panel(&mut self, ui: &mut egui::Ui, path: &Path) -> bool {
        if super::actions::inline_header(ui, "Shadow Lift", theme::color::TEXT_STRONG) {
            return true;
        }
        ui.label(
            egui::RichText::new(
                "Brightens the darkest part of the picture between two times, in place of the \
                 crush and brightness there. Type times as the player shows them, like 4:57.",
            )
            .size(11.5)
            .color(theme::color::TEXT_WEAK),
        );

        let rows = self.files.entry(path.to_owned()).or_default();
        let before = rows.clone();
        let mut remove = None;
        for (i, row) in rows.iter_mut().enumerate() {
            ui.horizontal(|ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut row.start)
                        .desired_width(58.0)
                        .hint_text("4:56"),
                );
                ui.label("to");
                ui.add(
                    egui::TextEdit::singleline(&mut row.end)
                        .desired_width(58.0)
                        .hint_text("4:59"),
                );
                ui.add(
                    egui::DragValue::new(&mut row.gain)
                        .range(MIN_GAIN..=MAX_GAIN)
                        .speed(0.1)
                        .fixed_decimals(1)
                        .prefix("x"),
                )
                .on_hover_text(
                    "Strength: how much the dark detail is stretched (4 is a good start)",
                );
                if ui
                    .button(icons::TRASH)
                    .on_hover_text("Remove this range")
                    .clicked()
                {
                    remove = Some(i);
                }
            });
            if let Some(Err(e)) = row.parsed() {
                ui.label(
                    egui::RichText::new(e)
                        .size(11.0)
                        .color(theme::color::DANGER),
                );
            }
        }
        if let Some(i) = remove {
            rows.remove(i);
        }
        if ui.button("Add range").clicked() {
            rows.push(Row::blank());
        }
        if rows.is_empty() {
            ui.label(
                egui::RichText::new("No ranges: the whole film uses the Luma Crush setting.")
                    .size(11.5)
                    .color(theme::color::TEXT_WEAK),
            );
        }
        if *rows != before {
            self.changed = true;
        }
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(start: &str, end: &str, gain: f64) -> Row {
        Row {
            start: start.into(),
            end: end.into(),
            gain,
        }
    }

    fn with(path: &str, rows: Vec<Row>) -> ShadowLift {
        let mut l = ShadowLift::default();
        l.files.insert(PathBuf::from(path), rows);
        l
    }

    #[test]
    fn typed_rows_become_sorted_ranges() {
        let l = with(
            "/a.mkv",
            vec![
                row("7:00", "7:05", 5.0),
                row("4:56", "4:58.4", 4.0),
                row("", "", 4.0),
            ],
        );
        assert_eq!(
            l.ranges_for(Path::new("/a.mkv")).unwrap(),
            vec![
                LiftRange::new(296.0, 298.4, 4.0),
                LiftRange::new(420.0, 425.0, 5.0)
            ]
        );
        assert!(l.ranges_for(Path::new("/other.mkv")).unwrap().is_empty());
    }

    #[test]
    fn a_dragged_strength_is_rounded_to_one_decimal() {
        let l = with("/a.mkv", vec![row("4:56", "4:59", 4.000_000_000_000_001)]);
        assert_eq!(
            l.ranges_for(Path::new("/a.mkv")).unwrap(),
            vec![LiftRange::new(296.0, 299.0, 4.0)]
        );
        let l = with("/a.mkv", vec![row("4:56", "4:59", 4.299_999_999_999_999)]);
        assert_eq!(l.ranges_for(Path::new("/a.mkv")).unwrap()[0].gain, 4.3);
    }

    #[test]
    fn a_typo_or_an_overlap_refuses_the_job_instead_of_leaving_the_range_out() {
        let bad = |rows: Vec<Row>| {
            with("/a.mkv", rows)
                .ranges_for(Path::new("/a.mkv"))
                .unwrap_err()
        };
        assert!(bad(vec![row("4:5x", "4:59", 4.0)]).starts_with("Shadow lift: start:"));
        assert!(bad(vec![row("4:56", "", 4.0)]).contains("end:"));
        assert!(bad(vec![row("4:59", "4:56", 4.0)]).contains("before"));
        assert!(bad(vec![row("4:56", "4:59", 4.0), row("4:58", "5:00", 4.0)]).contains("overlap"));
    }

    #[test]
    fn only_complete_valid_rows_are_saved_and_come_back() {
        let l = with(
            "/a.mkv",
            vec![
                row("4:56", "4:59", 4.0),
                row("4:5x", "5:00", 4.0),
                row("", "", 4.0),
            ],
        );
        let saved = l.to_saved();
        assert_eq!(
            saved,
            BTreeMap::from([(
                "/a.mkv".to_string(),
                vec![LiftRange::new(296.0, 299.0, 4.0)]
            )])
        );
        let back = ShadowLift::from_saved(&saved);
        assert_eq!(
            back.ranges_for(Path::new("/a.mkv")).unwrap(),
            vec![LiftRange::new(296.0, 299.0, 4.0)]
        );
        assert_eq!(back.files[Path::new("/a.mkv")][0], row("4:56", "4:59", 4.0));
        assert!(ShadowLift::default().to_saved().is_empty());
    }

    #[test]
    fn a_file_with_no_ranges_is_not_saved() {
        assert!(with("/a.mkv", vec![]).to_saved().is_empty());
        assert!(with("/a.mkv", vec![row("", "", 4.0)]).to_saved().is_empty());
    }
}

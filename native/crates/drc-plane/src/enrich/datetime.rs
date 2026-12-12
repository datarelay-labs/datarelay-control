//! The slice of CPython 3.12 `datetime` used by `normalize` rules and
//! `now_utc`: `datetime.fromisoformat`, `astimezone(timezone.utc)`,
//! `datetime.fromtimestamp(x, tz=timezone.utc)` and `isoformat()`.
//!
//! The parser is a line-by-line port of `Modules/_datetimemodule.c`,
//! including its quirks (any character may separate date and time, extra
//! fractional digits are ignored, reads past the end see a NUL byte), so
//! accepted inputs, results and error messages match exactly.

use std::time::{SystemTime, UNIX_EPOCH};

use drc_core::pystr;

use super::{Civil, Host, RResult, Raise, RaiseKind};

const MAX_ORDINAL: i64 = 3_652_059;
const US_PER_DAY: i64 = 86_400_000_000;

const DAYS_IN_MONTH: [i32; 13] = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
const DAYS_BEFORE_MONTH: [i32; 13] = [0, 0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];

fn is_leap(year: i32) -> bool {
    let y = year as u32;
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in_month(year: i32, month: i32) -> i32 {
    if month == 2 && is_leap(year) {
        29
    } else {
        DAYS_IN_MONTH[month as usize]
    }
}

fn days_before_month(year: i32, month: i32) -> i32 {
    let mut days = DAYS_BEFORE_MONTH[month as usize];
    if month > 2 && is_leap(year) {
        days += 1;
    }
    days
}

fn days_before_year(year: i32) -> i32 {
    let y = year - 1;
    y * 365 + y / 4 - y / 100 + y / 400
}

fn ymd_to_ord(year: i32, month: i32, day: i32) -> i32 {
    days_before_year(year) + days_before_month(year, month) + day
}

fn ord_to_ymd(ordinal: i32) -> (i32, i32, i32) {
    const DI4Y: i32 = 1461;
    const DI100Y: i32 = 36524;
    const DI400Y: i32 = 146_097;
    let ordinal = ordinal - 1;
    let n400 = ordinal / DI400Y;
    let mut n = ordinal % DI400Y;
    let mut year = n400 * 400 + 1;
    let n100 = n / DI100Y;
    n %= DI100Y;
    let n4 = n / DI4Y;
    n %= DI4Y;
    let n1 = n / 365;
    n %= 365;
    year += n100 * 100 + n4 * 4 + n1;
    if n1 == 4 || n100 == 4 {
        return (year - 1, 12, 31);
    }
    let leapyear = n1 == 3 && (n4 != 24 || n100 == 3);
    let mut month = (n + 50) >> 5;
    let month_index = month.clamp(0, 12) as usize;
    let mut preceding = DAYS_BEFORE_MONTH[month_index] + i32::from(month > 2 && leapyear);
    if preceding > n {
        month -= 1;
        preceding -= days_in_month(year, month.clamp(1, 12));
    }
    n -= preceding;
    (year, month, n + 1)
}

fn weekday(year: i32, month: i32, day: i32) -> i32 {
    (ymd_to_ord(year, month, day) + 6) % 7
}

fn iso_week1_monday(year: i32) -> i32 {
    let first_day = ymd_to_ord(year, 1, 1);
    let first_weekday = (first_day + 6) % 7;
    let mut week1_monday = first_day - first_weekday;
    if first_weekday > 3 {
        week1_monday += 7;
    }
    week1_monday
}

fn iso_to_ymd(iso_year: i32, iso_week: i32, iso_day: i32) -> Result<(i32, i32, i32), i32> {
    if iso_week <= 0 || iso_week >= 53 {
        let mut out_of_range = true;
        if iso_week == 53 {
            let first_weekday = weekday(iso_year, 1, 1);
            if first_weekday == 3 || (first_weekday == 2 && is_leap(iso_year)) {
                out_of_range = false;
            }
        }
        if out_of_range {
            return Err(-2);
        }
    }
    if iso_day <= 0 || iso_day >= 8 {
        return Err(-3);
    }
    let day_1 = iso_week1_monday(iso_year);
    let day_offset = (iso_week - 1) * 7 + iso_day - 1;
    Ok(ord_to_ymd(day_1 + day_offset))
}

/// A byte string read like a NUL-terminated C string.
struct CStr<'a>(&'a [u8]);

impl CStr<'_> {
    fn at(&self, i: usize) -> u8 {
        self.0.get(i).copied().unwrap_or(0)
    }

    fn digits(&self, p: &mut usize, n: usize, var: &mut i32) -> bool {
        for _ in 0..n {
            let c = self.at(*p);
            *p += 1;
            if !c.is_ascii_digit() {
                return false;
            }
            *var = *var * 10 + i32::from(c - b'0');
        }
        true
    }
}

fn find_separator(s: &CStr<'_>, len: usize) -> i64 {
    if len == 7 {
        return 7;
    }
    if s.at(4) == b'-' {
        if s.at(5) == b'W' {
            if len < 8 {
                return -1;
            }
            if len > 8 && s.at(8) == b'-' {
                if len == 9 {
                    return -1;
                }
                if len > 10 && s.at(10).is_ascii_digit() {
                    return 8;
                }
                return 10;
            }
            return 8;
        }
        return 10;
    }
    if s.at(4) == b'W' {
        let mut idx = 7;
        while idx < len {
            if !s.at(idx).is_ascii_digit() {
                break;
            }
            idx += 1;
        }
        if idx < 9 {
            return idx as i64;
        }
        return if idx % 2 == 0 { 7 } else { 8 };
    }
    8
}

fn parse_date(s: &CStr<'_>, len: usize) -> Result<(i32, i32, i32), i32> {
    let mut p = 0;
    let (mut year, mut month, mut day) = (0, 0, 0);
    if !s.digits(&mut p, 4, &mut year) {
        return Err(-1);
    }
    let uses_separator = s.at(p) == b'-';
    if uses_separator {
        p += 1;
    }
    if s.at(p) == b'W' {
        p += 1;
        let (mut iso_week, mut iso_day) = (0, 0);
        if !s.digits(&mut p, 2, &mut iso_week) {
            return Err(-3);
        }
        if p < len {
            if uses_separator {
                let c = s.at(p);
                p += 1;
                if c != b'-' {
                    return Err(-2);
                }
            }
            if !s.digits(&mut p, 1, &mut iso_day) {
                return Err(-4);
            }
        } else {
            iso_day = 1;
        }
        return iso_to_ymd(year, iso_week, iso_day).map_err(|rv| -3 + rv);
    }
    if !s.digits(&mut p, 2, &mut month) {
        return Err(-1);
    }
    if uses_separator {
        let c = s.at(p);
        p += 1;
        if c != b'-' {
            return Err(-2);
        }
    }
    if !s.digits(&mut p, 2, &mut day) {
        return Err(-1);
    }
    Ok((year, month, day))
}

/// `parse_hh_mm_ss_ff` on `s[start..end]`; returns `(rv, [h, m, s, us])`.
fn parse_hh_mm_ss_ff(s: &CStr<'_>, start: usize, end: usize) -> (i32, [i32; 4]) {
    let mut vals = [0i32; 4];
    let mut p = start;
    let mut has_separator = true;
    for i in 0..3 {
        if !s.digits(&mut p, 2, &mut vals[i]) {
            return (-3, vals);
        }
        let c = s.at(p);
        p += 1;
        if i == 0 {
            has_separator = c == b':';
        }
        if p >= end {
            return (i32::from(c != 0), vals);
        } else if has_separator && c == b':' {
            continue;
        } else if c == b'.' || c == b',' {
            break;
        } else if !has_separator {
            p -= 1;
        } else {
            return (-4, vals);
        }
    }
    let len_remains = end.saturating_sub(p);
    let to_parse = len_remains.min(6);
    if !s.digits(&mut p, to_parse, &mut vals[3]) {
        return (-3, vals);
    }
    const CORRECTION: [i32; 5] = [100_000, 10_000, 1_000, 100, 10];
    if to_parse < 6 {
        vals[3] *= CORRECTION[to_parse.saturating_sub(1)];
    }
    while s.at(p).is_ascii_digit() {
        p += 1;
    }
    (i32::from(s.at(p) != 0), vals)
}

struct TimeParts {
    rv: i32,
    hms: [i32; 4],
    tz_seconds: i32,
    tz_micro: i32,
}

fn parse_time(s: &CStr<'_>, len: usize) -> TimeParts {
    let mut tz_pos = 0;
    loop {
        let c = s.at(tz_pos);
        if c == b'Z' || c == b'+' || c == b'-' {
            break;
        }
        tz_pos += 1;
        if tz_pos >= len {
            break;
        }
    }
    let (rv, hms) = parse_hh_mm_ss_ff(s, 0, tz_pos);
    let mut out = TimeParts {
        rv,
        hms,
        tz_seconds: 0,
        tz_micro: 0,
    };
    if rv < 0 {
        return out;
    }
    if tz_pos == len {
        out.rv = if rv == 1 { -5 } else { 0 };
        return out;
    }
    if s.at(tz_pos) == b'Z' {
        out.rv = if s.at(tz_pos + 1) != 0 { -5 } else { 1 };
        return out;
    }
    let sign = if s.at(tz_pos) == b'-' { -1 } else { 1 };
    let (tz_rv, tz) = parse_hh_mm_ss_ff(s, tz_pos + 1, len);
    out.tz_seconds = sign * (tz[0] * 3600 + tz[1] * 60 + tz[2]);
    out.tz_micro = tz[3] * sign;
    out.rv = if tz_rv != 0 { -5 } else { 1 };
    out
}

/// Time zone of a parsed datetime.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Zone {
    Naive,
    /// The `timezone.utc` singleton.
    Utc,
    /// A fixed offset in microseconds (non-zero, strictly within one day).
    Fixed(i64),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct DateTime {
    civil: Civil,
    zone: Zone,
}

fn timedelta_repr(days: i64, seconds: i64, micro: i64) -> String {
    let mut parts = Vec::new();
    if days != 0 {
        parts.push(format!("days={days}"));
    }
    if seconds != 0 {
        parts.push(format!("seconds={seconds}"));
    }
    if micro != 0 {
        parts.push(format!("microseconds={micro}"));
    }
    let args = if parts.is_empty() {
        "0".to_owned()
    } else {
        parts.join(", ")
    };
    format!("datetime.timedelta({args})")
}

fn check_date(year: i32, month: i32, day: i32) -> RResult<()> {
    if !(1..=9999).contains(&year) {
        return Err(Raise::value(format!("year {year} is out of range")));
    }
    if !(1..=12).contains(&month) {
        return Err(Raise::value("month must be in 1..12"));
    }
    if day < 1 || day > days_in_month(year, month) {
        return Err(Raise::value("day is out of range for month"));
    }
    Ok(())
}

fn check_time(hour: i32, minute: i32, second: i32, micro: i32) -> RResult<()> {
    if !(0..=23).contains(&hour) {
        return Err(Raise::value("hour must be in 0..23"));
    }
    if !(0..=59).contains(&minute) {
        return Err(Raise::value("minute must be in 0..59"));
    }
    if !(0..=59).contains(&second) {
        return Err(Raise::value("second must be in 0..59"));
    }
    if !(0..=999_999).contains(&micro) {
        return Err(Raise::value("microsecond must be in 0..999999"));
    }
    Ok(())
}

fn utf8_width(lead: u8) -> usize {
    if lead & 0x80 == 0 {
        1
    } else {
        match lead & 0xf0 {
            0xe0 => 3,
            0xf0 => 4,
            _ => 2,
        }
    }
}

/// `datetime.fromisoformat(text)`.
fn fromisoformat(text: &str) -> RResult<DateTime> {
    let invalid = || Raise::value(format!("Invalid isoformat string: {}", pystr::repr(text)));
    if text.chars().count() < 7 {
        return Err(invalid());
    }
    let bytes = text.as_bytes();
    let len = bytes.len();
    let s = CStr(bytes);
    let separator = find_separator(&s, len);
    let date_len = usize::try_from(separator).unwrap_or(usize::MAX);
    let date = parse_date(&s, date_len);
    let mut time = TimeParts {
        rv: 0,
        hms: [0; 4],
        tz_seconds: 0,
        tz_micro: 0,
    };
    let (year, month, day) = match date {
        Ok(ymd) => ymd,
        Err(_) => return Err(invalid()),
    };
    if separator >= 0 && (len as i64) > separator {
        let mut p = date_len;
        p += utf8_width(s.at(p));
        let rest = bytes.get(p..).unwrap_or(&[]);
        time = parse_time(&CStr(rest), rest.len());
    }
    if time.rv < 0 {
        return Err(invalid());
    }
    let zone = if time.rv == 1 {
        if time.tz_seconds == 0 {
            Zone::Utc
        } else {
            let total = i64::from(time.tz_seconds) * 1_000_000 + i64::from(time.tz_micro);
            let days = total.div_euclid(US_PER_DAY);
            let rem = total.rem_euclid(US_PER_DAY);
            let (seconds, micro) = (rem / 1_000_000, rem % 1_000_000);
            if (days == -1 && seconds == 0 && micro < 1) || !(-1..1).contains(&days) {
                return Err(Raise::value(format!(
                    "offset must be a timedelta strictly between -timedelta(hours=24) and \
                     timedelta(hours=24), not {}.",
                    timedelta_repr(days, seconds, micro)
                )));
            }
            if total == 0 {
                Zone::Utc
            } else {
                Zone::Fixed(total)
            }
        }
    } else {
        Zone::Naive
    };
    let [hour, minute, second, microsecond] = time.hms;
    check_date(year, month, day)?;
    check_time(hour, minute, second, microsecond)?;
    Ok(DateTime {
        civil: Civil {
            year,
            month,
            day,
            hour,
            minute,
            second,
            microsecond,
        },
        zone,
    })
}

fn civil_to_us(c: &Civil) -> i64 {
    let ord = i64::from(ymd_to_ord(c.year, c.month, c.day));
    let tod = ((i64::from(c.hour) * 60 + i64::from(c.minute)) * 60 + i64::from(c.second))
        * 1_000_000
        + i64::from(c.microsecond);
    (ord - 1) * US_PER_DAY + tod
}

fn us_to_civil(total: i64) -> RResult<Civil> {
    let ord = total.div_euclid(US_PER_DAY) + 1;
    if !(1..=MAX_ORDINAL).contains(&ord) {
        return Err(Raise::overflow("date value out of range"));
    }
    let tod = total.rem_euclid(US_PER_DAY);
    let (year, month, day) = ord_to_ymd(ord as i32);
    let secs = tod / 1_000_000;
    Ok(Civil {
        year,
        month,
        day,
        hour: (secs / 3600) as i32,
        minute: (secs / 60 % 60) as i32,
        second: (secs % 60) as i32,
        microsecond: (tod % 1_000_000) as i32,
    })
}

/// `dt.astimezone(timezone.utc)` as naive UTC fields.
fn to_utc(dt: &DateTime, host: &dyn Host) -> RResult<Civil> {
    match dt.zone {
        Zone::Utc => Ok(dt.civil),
        Zone::Fixed(offset) => us_to_civil(civil_to_us(&dt.civil) - offset),
        Zone::Naive => host.local_to_utc(dt.civil),
    }
}

/// `isoformat()` of an aware UTC datetime with `+00:00` replaced by `Z`.
#[must_use]
pub fn utc_isoformat_z(c: &Civil) -> String {
    let mut out = format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
        c.year, c.month, c.day, c.hour, c.minute, c.second
    );
    if c.microsecond != 0 {
        out.push_str(&format!(".{:06}", c.microsecond));
    }
    out.push('Z');
    out
}

/// `datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)`
/// rendered as ISO 8601 with a `Z` suffix.
pub fn normalize_iso_text(text: &str, host: &dyn Host) -> RResult<String> {
    let dt = fromisoformat(&text.replace('Z', "+00:00"))?;
    Ok(utc_isoformat_z(&to_utc(&dt, host)?))
}

fn round_half_even(x: f64) -> f64 {
    let rounded = x.round();
    if (x - rounded).abs() == 0.5 {
        2.0 * (x / 2.0).round()
    } else {
        rounded
    }
}

/// Proleptic Gregorian date of a day count relative to 1970-01-01.
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (yoe + era * 400 + i64::from(m <= 2), m, d)
}

/// `datetime.fromtimestamp(ts, tz=timezone.utc)` rendered as ISO 8601 with a
/// `Z` suffix.
pub fn normalize_timestamp(ts: f64) -> RResult<String> {
    if ts.is_nan() {
        return Err(Raise::value("Invalid value NaN (not a number)"));
    }
    let mut intpart = ts.trunc();
    let mut floatpart = if ts.is_infinite() { 0.0 } else { ts - intpart };
    floatpart = round_half_even(floatpart * 1e6);
    if floatpart >= 1e6 {
        floatpart -= 1e6;
        intpart += 1.0;
    } else if floatpart < 0.0 {
        floatpart += 1e6;
        intpart -= 1.0;
    }
    let min = i64::MIN as f64;
    if !(min <= intpart && intpart < -min) {
        return Err(Raise::overflow(
            "timestamp out of range for platform time_t",
        ));
    }
    let timet = intpart as i64;
    let micro = floatpart as i32;
    let days = timet.div_euclid(86_400);
    let secs = timet.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    let Ok(tm_year) = i32::try_from(y - 1900) else {
        return Err(Raise::new(
            RaiseKind::Os(75),
            "[Errno 75] Value too large for defined data type",
        ));
    };
    let year = tm_year.wrapping_add(1900);
    let civil = Civil {
        year,
        month: m as i32,
        day: d as i32,
        hour: (secs / 3600) as i32,
        minute: (secs / 60 % 60) as i32,
        second: ((secs % 60) as i32).min(59),
        microsecond: micro,
    };
    check_date(civil.year, civil.month, civil.day)?;
    Ok(utc_isoformat_z(&civil))
}

/// `datetime.now(UTC).isoformat().replace("+00:00", "Z")`.
#[must_use]
pub fn now_utc_iso() -> String {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = i64::try_from(now.as_secs()).unwrap_or(0);
    let (y, m, d) = civil_from_days(secs.div_euclid(86_400));
    let tod = secs.rem_euclid(86_400);
    utc_isoformat_z(&Civil {
        year: y as i32,
        month: m as i32,
        day: d as i32,
        hour: (tod / 3600) as i32,
        minute: (tod / 60 % 60) as i32,
        second: (tod % 60) as i32,
        microsecond: now.subsec_micros() as i32,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enrich::PlainHost;

    fn norm(text: &str) -> Result<String, String> {
        normalize_iso_text(text, &PlainHost).map_err(|e| e.message)
    }

    #[test]
    fn iso_formats() {
        assert_eq!(
            norm("2024-01-15T10:30:00Z").unwrap(),
            "2024-01-15T10:30:00Z"
        );
        assert_eq!(
            norm("2024-01-15T10:30:00+05:30").unwrap(),
            "2024-01-15T05:00:00Z"
        );
        assert_eq!(
            norm("2024-01-15 10:30:00.5-01:00").unwrap(),
            "2024-01-15T11:30:00.500000Z"
        );
        assert_eq!(norm("20240115T103000").unwrap(), "2024-01-15T10:30:00Z");
        assert_eq!(norm("2024-W03-1").unwrap(), "2024-01-15T00:00:00Z");
        assert_eq!(norm("2024W031T01").unwrap(), "2024-01-15T01:00:00Z");
        assert_eq!(
            norm("2024-01-15T10:30:00.1234567").unwrap(),
            "2024-01-15T10:30:00.123456Z"
        );
        assert_eq!(
            norm("2024-01-15T10:30:00,25").unwrap(),
            "2024-01-15T10:30:00.250000Z"
        );
        assert_eq!(
            norm("2024-01-15\u{e9}10:30").unwrap(),
            "2024-01-15T10:30:00Z"
        );
        assert_eq!(
            norm("0001-01-01T00:00:00+00:00:00.5").unwrap(),
            "0001-01-01T00:00:00Z"
        );
    }

    #[test]
    fn iso_errors_match_cpython() {
        assert_eq!(
            norm("not a date").unwrap_err(),
            "Invalid isoformat string: 'not a date'"
        );
        assert_eq!(
            norm("2024").unwrap_err(),
            "Invalid isoformat string: '2024'"
        );
        assert_eq!(norm("2024-13-01").unwrap_err(), "month must be in 1..12");
        assert_eq!(
            norm("2024-02-30").unwrap_err(),
            "day is out of range for month"
        );
        assert_eq!(norm("0000-01-01").unwrap_err(), "year 0 is out of range");
        assert_eq!(
            norm("2024-01-01T24:00").unwrap_err(),
            "hour must be in 0..23"
        );
        assert_eq!(norm("0000-W01-1").unwrap_err(), "month must be in 1..12");
        assert_eq!(
            norm("2024-01-01T1230451").unwrap_err(),
            "Invalid isoformat string: '2024-01-01T1230451'"
        );
        assert_eq!(
            norm("2024-01-01T12:30:45:5").unwrap(),
            "2024-01-01T12:30:45.500000Z"
        );
        assert_eq!(
            norm("9999-12-31T23:59:59-00:30").unwrap_err(),
            "date value out of range"
        );
        assert_eq!(
            norm("2024-01-01T00:00+24:00").unwrap_err(),
            "offset must be a timedelta strictly between -timedelta(hours=24) and timedelta(hours=24), \
             not datetime.timedelta(days=1)."
        );
        let overflow = normalize_iso_text("0001-01-01T00:00:00+01:00", &PlainHost).unwrap_err();
        assert_eq!(
            (overflow.kind, overflow.message.as_str()),
            (RaiseKind::Overflow, "date value out of range")
        );
    }

    #[test]
    fn timestamps() {
        assert_eq!(normalize_timestamp(0.0).unwrap(), "1970-01-01T00:00:00Z");
        assert_eq!(
            normalize_timestamp(1_700_000_000.5).unwrap(),
            "2023-11-14T22:13:20.500000Z"
        );
        assert_eq!(
            normalize_timestamp(-1.25).unwrap(),
            "1969-12-31T23:59:58.750000Z"
        );
        assert_eq!(
            normalize_timestamp(0.0000005).unwrap(),
            "1970-01-01T00:00:00Z"
        );
        assert_eq!(
            normalize_timestamp(0.0000015).unwrap(),
            "1970-01-01T00:00:00.000002Z"
        );
        assert_eq!(
            normalize_timestamp(f64::NAN).unwrap_err().message,
            "Invalid value NaN (not a number)"
        );
        assert_eq!(
            normalize_timestamp(f64::INFINITY).unwrap_err().kind,
            RaiseKind::Overflow
        );
        assert_eq!(
            normalize_timestamp(1e15).unwrap_err().message,
            "year 31690708 is out of range"
        );
        assert_eq!(
            normalize_timestamp(1e18).unwrap_err().kind,
            RaiseKind::Os(75)
        );
        assert_eq!(
            normalize_timestamp(-1e18).unwrap_err().kind,
            RaiseKind::Os(75)
        );
        assert_eq!(
            normalize_timestamp(2f64.powi(63)).unwrap_err().kind,
            RaiseKind::Overflow
        );
        assert_eq!(
            normalize_timestamp(-62_135_596_800.0).unwrap(),
            "0001-01-01T00:00:00Z"
        );
        assert_eq!(
            normalize_timestamp(-62_135_596_801.0).unwrap_err().message,
            "year 0 is out of range"
        );
    }
}

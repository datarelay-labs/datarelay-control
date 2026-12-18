//! Built-in lookup tables for enrichment `lookup` rules.

use drc_core::pystr;

const AWS_REGIONS: &[(&str, &str)] = &[
    ("us-east-1", "US East (N. Virginia)"),
    ("us-east-2", "US East (Ohio)"),
    ("us-west-1", "US West (N. California)"),
    ("us-west-2", "US West (Oregon)"),
    ("eu-west-1", "EU (Ireland)"),
    ("eu-central-1", "EU (Frankfurt)"),
    ("ap-southeast-1", "Asia Pacific (Singapore)"),
    ("ap-northeast-1", "Asia Pacific (Tokyo)"),
];

const SEVERITY_LABELS: &[(&str, &str)] = &[
    ("1", "low"),
    ("2", "medium"),
    ("3", "high"),
    ("4", "critical"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("critical", "critical"),
];

type Table = &'static [(&'static str, &'static str)];

/// Table names accepted in rule definitions.
pub const TABLE_NAMES: &[&str] = &[
    "aws_regions",
    "aws-regions",
    "severity_labels",
    "severity-labels",
    "severity_mapping",
];

fn table(name: &str) -> Option<Table> {
    match name {
        "aws_regions" | "aws-regions" => Some(AWS_REGIONS),
        "severity_labels" | "severity-labels" | "severity_mapping" => Some(SEVERITY_LABELS),
        _ => None,
    }
}

fn get(table: Table, key: &str) -> Option<&'static str> {
    table.iter().find(|(k, _)| *k == key).map(|(_, v)| *v)
}

/// `name.strip().lower().replace("-", "_")`.
#[must_use]
pub fn normalize_table_name(name: &str) -> String {
    pystr::strip(name).to_lowercase().replace('-', "_")
}

/// True when `name` (as written or normalized) names a lookup table.
#[must_use]
pub fn table_exists(name: &str) -> bool {
    let raw = pystr::strip(name);
    table(raw).is_some() || table(&normalize_table_name(raw)).is_some()
}

/// Resolve `key` in the named table (exact key first, then lowercased).
#[must_use]
pub fn lookup_value(table_name: &str, key: &str) -> Option<&'static str> {
    let raw = pystr::strip(table_name);
    let table = table(raw).or_else(|| table(&normalize_table_name(raw)))?;
    let lookup_key = pystr::strip(key);
    get(table, lookup_key).or_else(|| get(table, &lookup_key.to_lowercase()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lookups() {
        assert_eq!(
            lookup_value(" AWS-Regions ", " us-east-1 "),
            Some("US East (N. Virginia)")
        );
        assert_eq!(lookup_value("severity_mapping", "HIGH"), Some("high"));
        assert_eq!(lookup_value("severity_labels", "5"), None);
        assert_eq!(lookup_value("nope", "1"), None);
        assert!(table_exists("Severity-Labels"));
        assert!(!table_exists("other"));
    }
}

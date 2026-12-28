//! Field-name and value-pattern sensitive detection rules with the
//! false-positive policy (M5, F-156).

use std::collections::HashSet;

use crate::text;

pub const CLASS_SECRET: &str = "secret";
pub const CLASS_PII: &str = "pii";
pub const CLASS_SECURITY_METADATA: &str = "security_metadata";
pub const METHOD_FIELD_NAME: &str = "field_name";
pub const METHOD_PATTERN: &str = "pattern";

const SECRET_TIER_B_SUBSTRINGS: [&str; 7] = [
    "passwd",
    "credential",
    "privatekey",
    "apikey",
    "authorization",
    "set_cookie",
    "x-api-key",
];

const PII_EXACT_LEAVES: [&str; 29] = [
    "email",
    "e_mail",
    "mail_address",
    "phone",
    "mobile",
    "msisdn",
    "ssn",
    "social_security",
    "national_id",
    "date_of_birth",
    "dob",
    "birth_date",
    "full_name",
    "first_name",
    "last_name",
    "given_name",
    "family_name",
    "street_address",
    "home_address",
    "postal_code",
    "zip_code",
    // Payment card numbers (F-156).
    "card",
    "card_number",
    "card_no",
    "card_num",
    "credit_card",
    "creditcard",
    "cc_number",
    "payment_card",
];

const PII_COMPOUND_LEAVES: [&str; 3] = ["user_email", "customer_email", "billing_email"];

const SECURITY_METADATA_TERMS: [&str; 16] = [
    "auth_method",
    "authentication",
    "permission",
    "permissions",
    "role",
    "roles",
    "mfa",
    "mfa_enabled",
    "tls_version",
    "cipher",
    "ciphersuite",
    "security_level",
    "acl",
    "scopes",
    "oauth_scope",
    "grant_type",
];

const SECURITY_METADATA_SESSION_ALLOWED: [&str; 2] = ["session_auth", "session_security"];
const FP_STANDALONE_ID_LEAVES: [&str; 5] = ["id", "ids", "uuid", "guid", "uid"];
const FP_ID_SUFFIXES: [&str; 4] = ["_id", "_ids", "_uuid", "_guid"];
const FP_METRIC_SUBSTRINGS: [&str; 10] = [
    "count", "total", "num", "size", "length", "version", "type", "status", "enabled", "flag",
];
const FP_TOKEN_ALLOWED_LEAVES: [&str; 8] = [
    "access_token",
    "refresh_token",
    "id_token",
    "bearer_token",
    "api_key",
    "auth_token",
    "oauth_token",
    "token",
];
const FP_COOKIE_SECRET_LEAVES: [&str; 3] = ["cookie", "set_cookie", "cookies"];

/// Detection tier of a candidate match.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tier {
    /// Exact leaf names.
    A,
    /// Substring and value-pattern matches.
    B,
}

/// One rule hit (without the path/type columns added by batch detection).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuleHit {
    pub sensitivity_class: &'static str,
    pub detection_method: &'static str,
    pub matched_rule: String,
    pub matched_segment: String,
    pub pattern: Option<&'static str>,
}

pub use crate::text::py_lower;

/// Last path component, normalized (strip `[]`, lower case).
#[must_use]
pub fn leaf_segment(field_path: &str) -> String {
    if field_path == "$" {
        return String::new();
    }
    let remainder = if let Some(rest) = field_path.strip_prefix("$.") {
        rest
    } else if let Some(rest) = field_path.strip_prefix('$') {
        rest.trim_start_matches('.')
    } else {
        field_path
    };
    if remainder.is_empty() {
        return String::new();
    }
    let last = remainder.rsplit('.').next().unwrap_or(remainder);
    py_lower(&last.replace("[]", ""))
}

fn fp_blocks_id_suffix(leaf: &str) -> bool {
    FP_ID_SUFFIXES.iter().any(|s| leaf.ends_with(s))
}

/// Return true when a candidate match should proceed.
#[must_use]
pub fn apply_false_positive_policy(leaf: &str, sensitivity_class: &str, tier: Tier) -> bool {
    if leaf.is_empty() || FP_STANDALONE_ID_LEAVES.contains(&leaf) {
        return false;
    }
    if tier == Tier::B && FP_METRIC_SUBSTRINGS.iter().any(|s| leaf.contains(s)) {
        return false;
    }
    let session_allowed = SECURITY_METADATA_SESSION_ALLOWED.contains(&leaf);
    if sensitivity_class == CLASS_SECRET {
        if leaf.contains("token") && !FP_TOKEN_ALLOWED_LEAVES.contains(&leaf) {
            return false;
        }
        if leaf.contains("session") && !session_allowed {
            return false;
        }
        if leaf.contains("cookie") && !FP_COOKIE_SECRET_LEAVES.contains(&leaf) {
            return false;
        }
    }
    if sensitivity_class == CLASS_SECRET || sensitivity_class == CLASS_PII {
        if tier != Tier::A && fp_blocks_id_suffix(leaf) {
            return false;
        }
        if leaf.contains("user") && !PII_COMPOUND_LEAVES.contains(&leaf) {
            return false;
        }
    }
    if sensitivity_class == CLASS_SECURITY_METADATA {
        if tier != Tier::A && fp_blocks_id_suffix(leaf) {
            return false;
        }
        if leaf.contains("session") && !session_allowed {
            return false;
        }
    }
    true
}

/// Field-name rule engine configured with the control plane's secret field names.
#[derive(Debug, Clone, Default)]
pub struct FieldNameRules {
    sensitive_field_names: HashSet<String>,
}

impl FieldNameRules {
    #[must_use]
    pub fn new(sensitive_field_names: impl IntoIterator<Item = String>) -> Self {
        Self {
            sensitive_field_names: sensitive_field_names.into_iter().collect(),
        }
    }

    fn match_secret(&self, leaf: &str) -> Option<(String, String)> {
        if FP_COOKIE_SECRET_LEAVES.contains(&leaf)
            && apply_false_positive_policy(leaf, CLASS_SECRET, Tier::A)
        {
            return Some((format!("secret.leaf.{leaf}"), leaf.to_owned()));
        }
        if self.sensitive_field_names.contains(leaf)
            && apply_false_positive_policy(leaf, CLASS_SECRET, Tier::A)
        {
            return Some((format!("secret.leaf.{leaf}"), leaf.to_owned()));
        }
        let squashed = leaf.replace('_', "");
        for sub in SECRET_TIER_B_SUBSTRINGS {
            let variants = [
                sub.to_owned(),
                sub.replace('-', "_"),
                sub.replace('_', "-"),
                sub.replace('-', ""),
            ];
            let hit = variants
                .iter()
                .any(|v| leaf.contains(v.as_str()) || squashed.contains(v.as_str()));
            if hit && apply_false_positive_policy(leaf, CLASS_SECRET, Tier::B) {
                return Some((format!("secret.substring.{sub}"), sub.to_owned()));
            }
        }
        None
    }

    /// Return detection hits for one path (several classes may match).
    #[must_use]
    pub fn evaluate(&self, field_path: &str) -> Vec<RuleHit> {
        let leaf = leaf_segment(field_path);
        if leaf.is_empty() {
            return Vec::new();
        }
        let mut hits = Vec::new();
        let mut push = |class: &'static str, (rule, segment): (String, String)| {
            hits.push(RuleHit {
                sensitivity_class: class,
                detection_method: METHOD_FIELD_NAME,
                matched_rule: rule,
                matched_segment: segment,
                pattern: None,
            });
        };
        if let Some(m) = self.match_secret(&leaf) {
            push(CLASS_SECRET, m);
        }
        if let Some(m) = match_pii(&leaf) {
            push(CLASS_PII, m);
        }
        if let Some(m) = match_security_metadata(&leaf) {
            push(CLASS_SECURITY_METADATA, m);
        }
        hits
    }
}

fn match_pii(leaf: &str) -> Option<(String, String)> {
    let known = PII_EXACT_LEAVES.contains(&leaf)
        || PII_COMPOUND_LEAVES.contains(&leaf)
        || leaf == "email_verified"
        || leaf == "email_domain";
    (known && apply_false_positive_policy(leaf, CLASS_PII, Tier::A))
        .then(|| (format!("pii.leaf.{leaf}"), leaf.to_owned()))
}

fn match_security_metadata(leaf: &str) -> Option<(String, String)> {
    if leaf == "auth" && apply_false_positive_policy(leaf, CLASS_SECURITY_METADATA, Tier::A) {
        return Some(("security_metadata.leaf.auth".to_owned(), "auth".to_owned()));
    }
    for term in SECURITY_METADATA_TERMS {
        if leaf.contains(term)
            && apply_false_positive_policy(leaf, CLASS_SECURITY_METADATA, Tier::B)
        {
            return Some((format!("security_metadata.term.{term}"), term.to_owned()));
        }
    }
    if SECURITY_METADATA_SESSION_ALLOWED.contains(&leaf) {
        return Some((format!("security_metadata.leaf.{leaf}"), leaf.to_owned()));
    }
    None
}

/// Pattern email is allowed only where field-name PII rules allow the leaf.
#[must_use]
pub fn leaf_allows_pattern_pii(leaf: &str) -> bool {
    match_pii(leaf).is_some()
}

/// `"-----BEGIN" in value and "-----END" in value`.
#[must_use]
pub fn pem_pattern_match(value: &[u32]) -> bool {
    text::contains_ascii(value, "-----BEGIN") && text::contains_ascii(value, "-----END")
}

fn is_email_local(c: u32) -> bool {
    char::from_u32(c)
        .is_some_and(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '%' | '+' | '-'))
}

fn is_email_domain(c: u32) -> bool {
    char::from_u32(c).is_some_and(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-'))
}

fn is_ascii_alpha(c: u32) -> bool {
    char::from_u32(c).is_some_and(|c| c.is_ascii_alphabetic())
}

/// `re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", value)` (length-capped at 320).
#[must_use]
pub fn email_pattern_match(value: &[u32]) -> bool {
    if value.len() > 320 {
        return false;
    }
    // `$` also matches just before a final newline.
    let body = match value.last() {
        Some(&c) if c == u32::from('\n') => &value[..value.len() - 1],
        _ => value,
    };
    let Some(at) = body.iter().position(|&c| c == u32::from('@')) else {
        return false;
    };
    let (local, domain) = (&body[..at], &body[at + 1..]);
    if local.is_empty()
        || !local.iter().all(|&c| is_email_local(c))
        || !domain.iter().all(|&c| is_email_domain(c))
    {
        return false;
    }
    // The TLD follows the last dot (a valid dot is always the last one).
    let Some(dot) = domain.iter().rposition(|&c| c == u32::from('.')) else {
        return false;
    };
    let tld = &domain[dot + 1..];
    dot >= 1 && tld.len() >= 2 && tld.iter().all(|&c| is_ascii_alpha(c))
}

/// `re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text) is not None`.
#[must_use]
pub fn embedded_email_search(value: &[u32]) -> bool {
    let at = u32::from('@');
    let dot = u32::from('.');
    for (pos, &c) in value.iter().enumerate() {
        if c != at || pos == 0 || !is_email_local(value[pos - 1]) {
            continue;
        }
        let run_len = value[pos + 1..]
            .iter()
            .take_while(|&&c| is_email_domain(c))
            .count();
        let run = &value[pos + 1..pos + 1 + run_len];
        // `[A-Za-z0-9.-]+` then `\.` then two letters: a dot at k >= 1 with two letters after it.
        let found = (1..run.len()).any(|k| {
            let after = &run[k + 1..];
            run[k] == dot
                && after.len() >= 2
                && is_ascii_alpha(after[0])
                && is_ascii_alpha(after[1])
        });
        if found {
            return true;
        }
    }
    false
}

fn luhn_valid(digits: &[u32]) -> bool {
    let mut total = 0;
    for (index, &d) in digits.iter().rev().enumerate() {
        let mut number = d;
        if index % 2 == 1 {
            number *= 2;
            if number > 9 {
                number -= 9;
            }
        }
        total += number;
    }
    total % 10 == 0
}

/// Luhn-valid 13-19 digit card number written with space or hyphen groups
/// (`^\d{4}([ -])\d{4,6}(?:\1\d{4,6}){1,3}$` on the stripped text).
#[must_use]
pub fn card_pattern_match(value: &[u32]) -> bool {
    let txt = text::strip(value);
    if txt.len() > 23 || txt.len() < 5 {
        return false;
    }
    let sep = txt[4];
    if sep != u32::from(' ') && sep != u32::from('-') {
        return false;
    }
    let groups: Vec<&[u32]> = txt.split(|&c| c == sep).collect();
    if !(2..=4).contains(&groups.len()) || groups[0].len() != 4 {
        return false;
    }
    if !groups
        .iter()
        .all(|g| g.iter().all(|&c| text::is_decimal(c)))
    {
        return false;
    }
    if !groups[1..].iter().all(|g| (4..=6).contains(&g.len())) {
        return false;
    }
    let digits: Vec<u32> = groups
        .iter()
        .flat_map(|g| g.iter().filter_map(|&c| text::decimal_value(c)))
        .collect();
    (13..=19).contains(&digits.len()) && luhn_valid(&digits)
}

/// The value itself is sensitive (PEM, payment card or email), whatever its field.
#[must_use]
pub fn value_pattern_match(value: &[u32]) -> bool {
    card_pattern_match(value) || email_pattern_match(value) || pem_pattern_match(value)
}

/// At most one pattern hit per path (PEM, then payment card, then email).
#[must_use]
pub fn evaluate_pattern_rules(
    field_path: &str,
    inferred_type: &str,
    sample: Option<&[u32]>,
) -> Option<RuleHit> {
    let sample = sample.filter(|s| !s.is_empty())?;
    if inferred_type != "string" {
        return None;
    }
    let leaf = leaf_segment(field_path);
    let segment = if leaf.is_empty() {
        "value".to_owned()
    } else {
        leaf.clone()
    };
    let hit = |class: &'static str, rule: &str, pattern: &'static str| RuleHit {
        sensitivity_class: class,
        detection_method: METHOD_PATTERN,
        matched_rule: rule.to_owned(),
        matched_segment: segment.clone(),
        pattern: Some(pattern),
    };
    if pem_pattern_match(sample) && apply_false_positive_policy(&leaf, CLASS_SECRET, Tier::B) {
        return Some(hit(CLASS_SECRET, "pattern.pem", "pem"));
    }
    if card_pattern_match(sample) && apply_false_positive_policy(&leaf, CLASS_PII, Tier::B) {
        return Some(hit(CLASS_PII, "pattern.payment_card", "payment_card"));
    }
    if email_pattern_match(sample) {
        if !leaf_allows_pattern_pii(&leaf) {
            return None;
        }
        if apply_false_positive_policy(&leaf, CLASS_PII, Tier::B) {
            return Some(hit(CLASS_PII, "pattern.email", "email"));
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::text::code_points;

    fn rules() -> FieldNameRules {
        FieldNameRules::new(
            ["password", "token", "api_key", "secret", "client_secret"].map(String::from),
        )
    }

    fn classes(path: &str) -> Vec<(&'static str, String)> {
        rules()
            .evaluate(path)
            .into_iter()
            .map(|h| (h.sensitivity_class, h.matched_rule))
            .collect()
    }

    #[test]
    fn leaf_segments() {
        assert_eq!(leaf_segment("$.items[].password"), "password");
        assert_eq!(leaf_segment("$.User.EMAIL"), "email");
        assert_eq!(leaf_segment("$['a.b']"), "b']");
        assert_eq!(leaf_segment("$"), "");
        assert_eq!(leaf_segment("$..x"), "x");
    }

    #[test]
    fn field_name_rules() {
        assert_eq!(
            classes("$.password"),
            vec![(CLASS_SECRET, "secret.leaf.password".to_owned())]
        );
        assert_eq!(classes("$.user_id"), vec![]);
        assert_eq!(
            classes("$.email"),
            vec![(CLASS_PII, "pii.leaf.email".to_owned())]
        );
        assert_eq!(
            classes("$.db_passwd"),
            vec![(CLASS_SECRET, "secret.substring.passwd".to_owned())]
        );
        assert_eq!(
            classes("$.x_api_key"),
            vec![(CLASS_SECRET, "secret.substring.apikey".to_owned())]
        );
        assert_eq!(
            classes("$.user_roles"),
            vec![(
                CLASS_SECURITY_METADATA,
                "security_metadata.term.role".to_owned()
            )]
        );
        assert_eq!(
            classes("$.session_auth"),
            vec![(
                CLASS_SECURITY_METADATA,
                "security_metadata.leaf.session_auth".to_owned()
            )]
        );
        assert_eq!(
            classes("$.cookies"),
            vec![(CLASS_SECRET, "secret.leaf.cookies".to_owned())]
        );
        assert_eq!(classes("$.permission_count"), vec![]);
    }

    #[test]
    fn patterns() {
        assert!(email_pattern_match(&code_points("a.b+c@example.co\n")));
        assert!(!email_pattern_match(&code_points("a@example.c")));
        assert!(!email_pattern_match(&code_points("a@.com")));
        assert!(email_pattern_match(&code_points("a@x..com")));
        assert!(card_pattern_match(&code_points(" 4111-1111-1111-1111 ")));
        assert!(card_pattern_match(&code_points("4111 1111 1111 1111")));
        assert!(!card_pattern_match(&code_points("4111-1111 1111-1111")));
        assert!(!card_pattern_match(&code_points("4111111111111111")));
        assert!(!card_pattern_match(&code_points("4111-1111-1111-1112")));
        assert!(embedded_email_search(&code_points(
            "mail me: bob@corp.io please"
        )));
        assert!(!embedded_email_search(&code_points("@corp.io")));
        assert!(!embedded_email_search(&code_points("a@b.c")));
        assert!(embedded_email_search(&code_points("a@b.cd9")));
    }

    #[test]
    fn pattern_rules_order() {
        let pem = code_points("-----BEGIN KEY-----x-----END KEY-----");
        assert_eq!(
            evaluate_pattern_rules("$.blob", "string", Some(&pem))
                .unwrap()
                .matched_rule,
            "pattern.pem"
        );
        let mail = code_points("x@y.com");
        assert_eq!(
            evaluate_pattern_rules("$.email", "string", Some(&mail))
                .unwrap()
                .matched_rule,
            "pattern.email"
        );
        assert!(evaluate_pattern_rules("$.note", "string", Some(&mail)).is_none());
        assert!(evaluate_pattern_rules("$.email", "integer", Some(&mail)).is_none());
    }
}

//! Payload conditions of AI policy rules (regex, keyword and sensitive classes).

use std::collections::HashSet;

use drc_regex::{Flags, PyRegex, RegexError};

use crate::rules::{CLASS_PII, CLASS_SECRET, CLASS_SECURITY_METADATA};
use crate::text::{self, PyText};

/// Condition of one AI policy rule as stored by the control plane.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AiCondition {
    /// `re.search(pattern, text, re.IGNORECASE if ignore_case else 0)`.
    Regex { pattern: String, ignore_case: bool },
    /// Substring test, case-folded with `str.lower()` when `ignore_case`.
    Keyword { keyword: PyText, ignore_case: bool },
    /// Any PII finding.
    Pii,
    /// Any secret finding.
    SecretPattern,
    /// Any PII, secret or security-metadata finding.
    SensitiveContent,
    /// Unknown inspection type (never matches).
    Unknown,
}

fn cps(t: &PyText) -> Vec<u32> {
    match t {
        PyText::Utf8(s) => text::code_points(s),
        PyText::CodePoints(c) => c.clone(),
    }
}

/// `str.lower()` over code points (lone surrogates are left untouched).
fn lower(cps: &[u32]) -> Vec<u32> {
    text::lower_code_points(cps)
}

fn contains(haystack: &[u32], needle: &[u32]) -> bool {
    needle.is_empty() || haystack.windows(needle.len()).any(|w| w == needle)
}

fn regex_matches(pattern: &str, ignore_case: bool, text: &PyText) -> bool {
    if pattern.is_empty() {
        return false;
    }
    let Ok(regex) = PyRegex::compile(
        pattern,
        Flags {
            ignore_case,
            ..Flags::default()
        },
    ) else {
        // Python: `re.error` -> no match.
        return false;
    };
    let subject = match text {
        PyText::Utf8(s) => s.clone(),
        PyText::CodePoints(c) => text::to_string_lossy(c),
    };
    match regex.is_match(&subject) {
        Ok(found) => found,
        // Fail closed: a pattern that exhausts the backtracking budget is treated
        // as matching so the strictest configured action still applies.
        Err(RegexError::Limit) => true,
        Err(RegexError::Invalid(_)) => false,
    }
}

/// Evaluate every condition against `text`; returns one flag per condition.
#[must_use]
pub fn ai_rule_matches(
    text: &PyText,
    conditions: &[AiCondition],
    finding_classes: &HashSet<String>,
) -> Vec<bool> {
    let text_cps = cps(text);
    let mut lowered: Option<Vec<u32>> = None;
    conditions
        .iter()
        .map(|condition| match condition {
            AiCondition::Regex {
                pattern,
                ignore_case,
            } => regex_matches(pattern, *ignore_case, text),
            AiCondition::Keyword {
                keyword,
                ignore_case,
            } => {
                let kw = cps(keyword);
                if kw.is_empty() {
                    false
                } else if *ignore_case {
                    let hay = lowered.get_or_insert_with(|| lower(&text_cps));
                    contains(hay, &lower(&kw))
                } else {
                    contains(&text_cps, &kw)
                }
            }
            AiCondition::Pii => finding_classes.contains(CLASS_PII),
            AiCondition::SecretPattern => finding_classes.contains(CLASS_SECRET),
            AiCondition::SensitiveContent => [CLASS_PII, CLASS_SECRET, CLASS_SECURITY_METADATA]
                .iter()
                .any(|c| finding_classes.contains(*c)),
            AiCondition::Unknown => false,
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(s: &str) -> PyText {
        PyText::Utf8(s.to_owned())
    }

    #[test]
    fn regex_keyword_and_classes() {
        let classes: HashSet<String> = ["secret".to_owned()].into_iter().collect();
        let conds = vec![
            AiCondition::Regex {
                pattern: r"sk-[a-z0-9]{4}".into(),
                ignore_case: true,
            },
            AiCondition::Regex {
                pattern: "(".into(),
                ignore_case: true,
            },
            AiCondition::Keyword {
                keyword: t("CONFIDENTIAL"),
                ignore_case: true,
            },
            AiCondition::Keyword {
                keyword: t("CONFIDENTIAL"),
                ignore_case: false,
            },
            AiCondition::Keyword {
                keyword: t(""),
                ignore_case: true,
            },
            AiCondition::Pii,
            AiCondition::SecretPattern,
            AiCondition::SensitiveContent,
            AiCondition::Unknown,
        ];
        let got = ai_rule_matches(&t("Key SK-AB12 is confidential"), &conds, &classes);
        assert_eq!(
            got,
            vec![true, false, true, false, false, false, true, true, false]
        );
    }

    #[test]
    fn lower_keeps_surrogates() {
        assert_eq!(
            lower(&[u32::from('A'), 0xD800, u32::from('Σ')]),
            vec![u32::from('a'), 0xD800, u32::from('σ')]
        );
    }
}

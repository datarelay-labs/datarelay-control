//! Basic JSONPath field mapping (output field -> source path).

use std::sync::Arc;

use drc_core::{Value, new_map, pystr};
use drc_jsonpath::JsonPath;

use crate::error::{PlaneError, Result};
use crate::pass_through::PassThrough;
use crate::paths;

/// A compiled basic mapping: ordered `output_field -> JSONPath` rules plus the
/// optional unknown-field pass-through.
#[derive(Debug, Clone)]
pub struct BasicMapping {
    fields: Vec<(Arc<str>, JsonPath)>,
    pass_through: Option<PassThrough>,
}

impl BasicMapping {
    /// Compile `(output_field, source_path)` rules in persisted order.
    pub fn compile(rules: &[(String, String)], pass_through_unmapped: bool) -> Result<Self> {
        let mut fields = Vec::with_capacity(rules.len());
        for (out_field, expr) in rules {
            let compiled = paths::compile(Some(expr)).map_err(|_| {
                PlaneError::mapping(format!(
                    "Invalid JSONPath for output field {}: {}",
                    pystr::repr(out_field),
                    pystr::repr(expr)
                ))
            })?;
            fields.push((Arc::from(out_field.as_str()), compiled));
        }
        let pass_through = if pass_through_unmapped {
            Some(PassThrough::compile(
                rules.iter().map(|(_, path)| path.as_str()),
            )?)
        } else {
            None
        };
        Ok(Self {
            fields,
            pass_through,
        })
    }

    /// Names of the mapped output fields, in persisted order.
    pub fn output_fields(&self) -> impl Iterator<Item = &Arc<str>> {
        self.fields.iter().map(|(name, _)| name)
    }

    /// Project one event. Output values share structure with the event
    /// (copy-on-write), so no deep copy is made.
    pub fn apply(&self, event: &Value) -> Result<Value> {
        if event.as_object().is_none() {
            return Err(PlaneError::mapping(format!(
                "apply_compiled_mapping expects dict event, got {}",
                event.type_name()
            )));
        }
        if self.fields.is_empty() {
            return Ok(event.clone());
        }
        let mut output = new_map();
        for (out_field, expr) in &self.fields {
            let value = paths::find_first(expr, event)?.map_or(Value::Null, |m| m.value);
            output.insert(Arc::clone(out_field), value);
        }
        let output = Value::object(output);
        match &self.pass_through {
            Some(pt) => pt.merge(event, output),
            None => Ok(output),
        }
    }
}

#[cfg(test)]
mod tests {
    use drc_core::json;

    use super::*;

    fn doc(text: &str) -> Value {
        json::parse(text).expect("valid json")
    }

    fn rules(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs
            .iter()
            .map(|(a, b)| ((*a).to_owned(), (*b).to_owned()))
            .collect()
    }

    #[test]
    fn maps_fields_and_passes_unmapped_through() {
        let m = BasicMapping::compile(&rules(&[("user", "$.u.name"), ("n", "$.n")]), true).unwrap();
        let out = m
            .apply(&doc(r#"{"u":{"name":"kim","age":3},"n":1,"extra":true}"#))
            .unwrap();
        assert_eq!(
            out,
            doc(r#"{"user":"kim","n":1,"u":{"age":3},"extra":true}"#)
        );
    }

    #[test]
    fn drop_policy_keeps_only_mapped_fields_and_nulls_for_missing() {
        let m = BasicMapping::compile(&rules(&[("a", "$.a"), ("z", "$.nope")]), false).unwrap();
        assert_eq!(
            m.apply(&doc(r#"{"a":[1],"b":2}"#)).unwrap(),
            doc(r#"{"a":[1],"z":null}"#)
        );
    }

    #[test]
    fn no_rules_returns_the_event() {
        let m = BasicMapping::compile(&[], true).unwrap();
        assert_eq!(m.apply(&doc(r#"{"a":1}"#)).unwrap(), doc(r#"{"a":1}"#));
    }

    #[test]
    fn invalid_rule_reports_field_and_path() {
        let err = BasicMapping::compile(&rules(&[("f", "a b")]), true).unwrap_err();
        assert_eq!(err.message, "Invalid JSONPath for output field 'f': 'a b'");
    }

    #[test]
    fn non_dict_event_is_rejected() {
        let m = BasicMapping::compile(&rules(&[("a", "$.a")]), true).unwrap();
        assert_eq!(
            m.apply(&doc("[1]")).unwrap_err().message,
            "apply_compiled_mapping expects dict event, got list"
        );
    }
}

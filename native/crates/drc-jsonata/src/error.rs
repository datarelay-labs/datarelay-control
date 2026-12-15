//! Error codes and message templates.
//!
//! Messages reproduce the reference implementation (jsonata-python 0.7.2)
//! byte for byte, including its quirks (the word "Object" where jsonata-js
//! says "function", and positional rather than named placeholder filling).

use std::fmt;

/// Public error type of the engine.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{message}")]
pub struct JsonataError {
    /// JSONata error code (`S0201`, `T2001`, ...). Failures that the reference
    /// implementation raised as plain Python exceptions carry the Python
    /// exception class name instead (`TypeError`, `ValueError`, ...).
    pub code: String,
    /// Message text, identical to `str(exc)` of the reference implementation.
    pub message: String,
    /// Character offset in the expression, when known.
    pub position: Option<usize>,
}

/// Internal error with the structured arguments needed to re-render messages.
///
/// Boxed so that `Result<_, JErr>` stays one pointer wide on the hot path.
#[derive(Debug, Clone)]
pub(crate) struct JErr(Box<JErrData>);

#[derive(Debug, Clone)]
pub(crate) struct JErrData {
    pub code: String,
    pub location: i64,
    pub current: Option<String>,
    pub expected: Option<String>,
    pub extra: Option<String>,
    pub message: String,
    /// True for errors that mirror a plain Python exception (no JSONata code).
    pub python: bool,
}

pub(crate) type JResult<T> = Result<T, JErr>;

impl JErr {
    /// `JException(code, location, current, expected[, extra])`.
    pub fn new(
        code: &str,
        location: i64,
        current: Option<String>,
        expected: Option<String>,
        extra: Option<String>,
    ) -> Self {
        let has_extra = extra.is_some();
        let mut args = vec![current.clone(), expected.clone()];
        if has_extra {
            args.push(extra.clone());
        }
        let message = render(code, &args);
        Self(Box::new(JErrData {
            code: code.to_string(),
            location,
            current,
            expected,
            extra,
            message,
            python: false,
        }))
    }

    pub fn code(code: &str, location: i64) -> Self {
        Self::new(code, location, None, None, None)
    }

    pub fn with1(code: &str, location: i64, current: impl Into<String>) -> Self {
        Self::new(code, location, Some(current.into()), None, None)
    }

    /// Mirror of a plain Python exception (`TypeError("...")`).
    pub fn py(class: &str, message: impl Into<String>) -> Self {
        Self(Box::new(JErrData {
            code: class.to_string(),
            location: -1,
            current: None,
            expected: None,
            extra: None,
            message: message.into(),
            python: true,
        }))
    }

    pub fn type_error(message: impl Into<String>) -> Self {
        Self::py("TypeError", message)
    }

    pub fn value_error(message: impl Into<String>) -> Self {
        Self::py("ValueError", message)
    }

    pub fn is_signature_error(&self) -> bool {
        !self.python && (self.code == "T0410" || self.code == "T0412")
    }

    /// Re-create the error with a function name as the `expected` argument.
    pub fn named(&self, name: &str) -> Self {
        Self::new(
            &self.code,
            self.location,
            self.current.clone(),
            Some(name.to_string()),
            self.extra.clone(),
        )
    }

    pub fn into_public(self) -> JsonataError {
        let data = *self.0;
        JsonataError {
            code: data.code,
            message: data.message,
            position: if data.python || data.location < 0 {
                None
            } else {
                usize::try_from(data.location).ok()
            },
        }
    }
}

impl std::ops::Deref for JErr {
    type Target = JErrData;

    fn deref(&self) -> &JErrData {
        &self.0
    }
}

impl std::ops::DerefMut for JErr {
    fn deref_mut(&mut self) -> &mut JErrData {
        &mut self.0
    }
}

impl fmt::Display for JErr {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

/// Fill placeholders positionally like `JException.msg`.
fn render(code: &str, args: &[Option<String>]) -> String {
    let Some(template) = template(code) else {
        return format!("JSonataException {code}");
    };
    if template == "{{{message}}}" {
        return args
            .first()
            .cloned()
            .flatten()
            .unwrap_or_else(|| "None".to_string());
    }
    let mut out = String::with_capacity(template.len() + 16);
    let mut next = args.iter();
    let bytes = template.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if let Some(len) = placeholder_len(&template[i..]) {
            let value = next.next().cloned().flatten();
            out.push_str(value.as_deref().unwrap_or("undefined"));
            i += len;
        } else {
            let ch = template[i..].chars().next().unwrap_or('\0');
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

/// Length of a `{{word}}` or `{{{word}}}` placeholder at the start of `s`.
fn placeholder_len(s: &str) -> Option<usize> {
    let b = s.as_bytes();
    let word = |start: usize| {
        let mut j = start;
        while j < b.len() && (b[j].is_ascii_alphanumeric() || b[j] == b'_') {
            j += 1;
        }
        j
    };
    if b.starts_with(b"{{{") {
        let end = word(3);
        if end > 3 && b[end..].starts_with(b"}}}") {
            return Some(end + 3);
        }
    }
    if b.starts_with(b"{{") {
        let end = word(2);
        if end > 2 && b[end..].starts_with(b"}}") {
            return Some(end + 2);
        }
    }
    None
}

fn template(code: &str) -> Option<&'static str> {
    Some(match code {
        "S0101" => "String literal must be terminated by a matching quote",
        "S0102" => "Number out of range: {{token}}",
        "S0103" => "Unsupported escape sequence: \\{{token}}",
        "S0104" => "The escape sequence \\u must be followed by 4 hex digits",
        "S0105" => "Quoted property name must be terminated with a backquote (`)",
        "S0106" => "Comment has no closing tag",
        "S0201" => "Syntax error: {{token}}",
        "S0202" => "Expected {{value}}, got {{token}}",
        "S0203" => "Expected {{value}} before end of expression",
        "S0204" => "Unknown operator: {{token}}",
        "S0205" => "Unexpected token: {{token}}",
        "S0206" => "Unknown expression type: {{token}}",
        "S0207" => "Unexpected end of expression",
        "S0208" => {
            "Parameter {{value}} of Object definition must be a variable name (start with $)"
        }
        "S0209" => "A predicate cannot follow a grouping expression in a step",
        "S0210" => "Each step can only have one grouping expression",
        "S0211" => "The symbol {{token}} cannot be used as a unary operator",
        "S0212" => "The left side of := must be a variable name (start with $)",
        "S0213" => "The literal value {{value}} cannot be used as a step within a path expression",
        "S0214" => "The right side of {{token}} must be a variable name (start with $)",
        "S0215" => "A context variable binding must precede any predicates on a step",
        "S0216" => "A context variable binding must precede the \"order-by\" clause on a step",
        "S0217" => "The object representing the \"parent\" cannot be derived from this expression",
        "S0301" => "Empty regular expressions are not allowed",
        "S0302" => "No terminating / in regular expression",
        "S0402" => "Choice groups containing parameterized types are not supported",
        "S0401" => "Type parameters can only be applied to functions and arrays",
        "S0500" => "Attempted to evaluate an expression containing syntax error(s)",
        "T0410" => "Argument {{index}} of Object {{token}} does not match Object signature",
        "T0411" => {
            "Context value is not a compatible type with argument {{index}} of Object {{token}}"
        }
        "T0412" => "Argument {{index}} of Object {{token}} must be an array of {{type}}",
        "D1001" => "Number out of range: {{value}}",
        "D1002" => "Cannot negate a non-numeric value: {{value}}",
        "T1003" => "Key in object structure must evaluate to a string; got: {{value}}",
        "D1004" => "Regular expression matches zero length string",
        "T1005" => "Attempted to invoke a non-function. Did you mean ${{{token}}}?",
        "T1006" => "Attempted to invoke a non-function",
        "T1007" => "Attempted to partially apply a non-function. Did you mean ${{{token}}}?",
        "T1008" => "Attempted to partially apply a non-function",
        "D1009" => "Multiple key definitions evaluate to same key: {{value}}",
        "D1011" => {
            "Stack overflow. Check for non-terminating recursive function.  Consider rewriting as tail-recursive"
        }
        "D1012" => "Evaluation timeout after {{value}} milliseconds. Check for infinite loop",
        "T1010" => {
            "The matcher Object argument passed to Object {{token}} does not return the correct object structure"
        }
        "T2001" => "The left side of the {{token}} operator must evaluate to a number",
        "T2002" => "The right side of the {{token}} operator must evaluate to a number",
        "T2003" => "The left side of the range operator (..) must evaluate to an integer",
        "T2004" => "The right side of the range operator (..) must evaluate to an integer",
        "D2005" => "The left side of := must be a variable name (start with $)",
        "T2006" => "The right side of the Object application operator ~> must be a function",
        "T2007" => {
            "Type mismatch when comparing values {{value}} and {{value2}} in order-by clause"
        }
        "T2008" => {
            "The expressions within an order-by clause must evaluate to numeric or string values"
        }
        "T2009" => {
            "The values {{value}} and {{value2}} either side of operator {{token}} must be of the same data type"
        }
        "T2010" => {
            "The expressions either side of operator {{token}} must evaluate to numeric or string values"
        }
        "T2011" => {
            "The insert/update clause of the transform expression must evaluate to an object: {{value}}"
        }
        "T2012" => {
            "The delete clause of the transform expression must evaluate to a string or array of strings: {{value}}"
        }
        "T2013" => {
            "The transform expression clones the input object using the $clone() function.  This has been overridden in the current scope by a non-function."
        }
        "D2014" => {
            "The size of the sequence allocated by the range operator (..) must not exceed 1e7.  Attempted to allocate {{value}}."
        }
        "D2015" => "The maximum sequence length of {{value}} was exceeded.",
        "D3001" => "Attempting to invoke string Object on Infinity or NaN",
        "D3010" => "Second argument of replace Object cannot be an empty string",
        "D3011" => "Fourth argument of replace Object must evaluate to a positive number",
        "D3012" => "Attempted to replace a matched string with a non-string value",
        "D3020" => "Third argument of split Object must evaluate to a positive number",
        "D3030" => "Unable to cast value to a number: {{value}}",
        "D3040" => "Third argument of match Object must evaluate to a positive number",
        "D3050" => {
            "The second argument of reduce Object must be a Object with at least two arguments"
        }
        "D3060" => "The sqrt Object cannot be applied to a negative number: {{value}}",
        "D3061" => {
            "The power Object has resulted in a value that cannot be represented as a JSON number: base={{value}}, exponent={{exp}}"
        }
        "D3070" => {
            "The single argument form of the sort Object can only be applied to an array of strings or an array of numbers.  Use the second argument to specify a comparison function"
        }
        "D3080" => "The picture string must only contain a maximum of two sub-pictures",
        "D3081" => {
            "The sub-picture must not contain more than one instance of the \"decimal-separator\" character"
        }
        "D3082" => {
            "The sub-picture must not contain more than one instance of the \"percent\" character"
        }
        "D3083" => {
            "The sub-picture must not contain more than one instance of the \"per-mille\" character"
        }
        "D3084" => {
            "The sub-picture must not contain both a \"percent\" and a \"per-mille\" character"
        }
        "D3085" => {
            "The mantissa part of a sub-picture must contain at least one character that is either an \"optional digit character\" or a member of the \"decimal digit family\""
        }
        "D3086" => {
            "The sub-picture must not contain a passive character that is preceded by an active character and that is followed by another active character"
        }
        "D3087" => {
            "The sub-picture must not contain a \"grouping-separator\" character that appears adjacent to a \"decimal-separator\" character"
        }
        "D3088" => {
            "The sub-picture must not contain a \"grouping-separator\" at the end of the integer part"
        }
        "D3089" => {
            "The sub-picture must not contain two adjacent instances of the \"grouping-separator\" character"
        }
        "D3090" => {
            "The integer part of the sub-picture must not contain a member of the \"decimal digit family\" that is followed by an instance of the \"optional digit character\""
        }
        "D3091" => {
            "The fractional part of the sub-picture must not contain an instance of the \"optional digit character\" that is followed by a member of the \"decimal digit family\""
        }
        "D3092" => {
            "A sub-picture that contains a \"percent\" or \"per-mille\" character must not contain a character treated as an \"exponent-separator\""
        }
        "D3093" => {
            "The exponent part of the sub-picture must comprise only of one or more characters that are members of the \"decimal digit family\""
        }
        "D3100" => {
            "The radix of the formatBase Object must be between 2 and 36.  It was given {{value}}"
        }
        "D3110" => {
            "The argument of the toMillis Object must be an ISO 8601 formatted timestamp. Given {{value}}"
        }
        "D3120" => "Syntax error in expression passed to Object eval: {{value}}",
        "D3121" => "Dynamic error evaluating the expression passed to Object eval: {{value}}",
        "D3130" => {
            "Formatting or parsing an integer as a sequence starting with {{value}} is not supported by this implementation"
        }
        "D3131" => "In a decimal digit pattern, all digits must be from the same decimal group",
        "D3132" => "Unknown component specifier {{value}} in date/time picture string",
        "D3133" => {
            "The \"name\" modifier can only be applied to months and days in the date/time picture string, not {{value}}"
        }
        "D3134" => "The timezone integer format specifier cannot have more than four digits",
        "D3135" => "No matching closing bracket \"]\" in date/time picture string",
        "D3136" => {
            "The date/time picture string is missing specifiers required to parse the timestamp"
        }
        "D3137" | "D3141" => "{{{message}}}",
        "D3138" => {
            "The $single() Object expected exactly 1 matching result.  Instead it matched more."
        }
        "D3139" => {
            "The $single() Object expected exactly 1 matching result.  Instead it matched 0."
        }
        "D3140" => "Malformed URL passed to ${{{function_name}}}(): {{value}}",
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_positionally() {
        let e = JErr::new(
            "T0410",
            -1,
            Some("2".into()),
            Some("substring".into()),
            None,
        );
        assert_eq!(
            e.message,
            "Argument 2 of Object substring does not match Object signature"
        );
        let e = JErr::code("S0102", 3);
        assert_eq!(e.message, "Number out of range: undefined");
        let e = JErr::with1("T1005", 0, "sum");
        assert_eq!(
            e.message,
            "Attempted to invoke a non-function. Did you mean $sum?"
        );
        assert_eq!(
            JErr::code("Unexpected", 1).message,
            "JSonataException Unexpected"
        );
        assert_eq!(JErr::with1("D3137", 1, "boom").message, "boom");
    }
}

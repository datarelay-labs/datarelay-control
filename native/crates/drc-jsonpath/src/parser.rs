//! Parser reproducing the jsonpath-ng 1.8 LALR grammar and its precedence rules.
//!
//! Binary operators are left associative with (low -> high) precedence
//! `..` < `.` < `|` < `&` < `where` < `wherenot`. The `[` token carries no
//! precedence in the PLY grammar, so whenever a bracket selector follows a
//! complete operand the parser *reduces* every pending binary operator first
//! and the selector then applies to the whole expression on its left (up to
//! the enclosing parenthesis): `a..b[0]` is `(a..b)[0]` and `a|b[0]` is
//! `(a|b)[0]`. A `[` in operand position starts a bracket primary instead.

use crate::error::ParseError;
use crate::lexer::{Tok, Token, tokenize};

/// JSONPath abstract syntax (mirrors the jsonpath-ng node types).
#[derive(Debug, Clone, PartialEq)]
pub enum Path {
    Root,
    This,
    Parent,
    /// Field names; a literal `*` selects every field of an object.
    Fields(Vec<String>),
    Index(Vec<i64>),
    Slice {
        start: Option<i64>,
        end: Option<i64>,
        step: Option<i64>,
    },
    Child(Box<Path>, Box<Path>),
    Descendants(Box<Path>, Box<Path>),
    Where(Box<Path>, Box<Path>),
    WhereNot(Box<Path>, Box<Path>),
    Union(Box<Path>, Box<Path>),
    Intersect(Box<Path>, Box<Path>),
}

struct P {
    toks: Vec<Token>,
    pos: usize,
}

fn tok_type(t: &Tok) -> String {
    match t {
        Tok::Lit(c) => c.to_string(),
        other => other.type_name().to_owned(),
    }
}

impl P {
    fn peek(&self) -> Option<&Token> {
        self.toks.get(self.pos)
    }

    fn error_here(&self) -> ParseError {
        match self.peek() {
            None => ParseError::parser("Parse error near the end of string!".to_owned()),
            Some(t) => ParseError::parser(format!(
                "Parse error at {}:{} near token {} ({})",
                t.line,
                t.col,
                t.tok.display_value(),
                tok_type(&t.tok)
            )),
        }
    }

    fn next_is_lit(&self, c: char) -> bool {
        matches!(self.peek(), Some(Token { tok: Tok::Lit(x), .. }) if *x == c)
    }

    fn expect_lit(&mut self, c: char) -> Result<(), ParseError> {
        if self.next_is_lit(c) {
            self.pos += 1;
            Ok(())
        } else {
            Err(self.error_here())
        }
    }

    fn binop_precedence(&self) -> Option<(u8, BinOp)> {
        Some(match &self.peek()?.tok {
            Tok::DoubleDot => (2, BinOp::Descendants),
            Tok::Lit('.') => (3, BinOp::Child),
            Tok::Lit('|') => (4, BinOp::Union),
            Tok::Lit('&') => (5, BinOp::Intersect),
            Tok::Where => (6, BinOp::Where),
            Tok::WhereNot => (7, BinOp::WhereNot),
            _ => return None,
        })
    }

    fn reduce(operands: &mut Vec<Path>, op: BinOp) {
        let rhs = Box::new(operands.pop().expect("rhs operand"));
        let lhs = Box::new(operands.pop().expect("lhs operand"));
        operands.push(match op {
            BinOp::Child => Path::Child(lhs, rhs),
            BinOp::Descendants => Path::Descendants(lhs, rhs),
            BinOp::Where => Path::Where(lhs, rhs),
            BinOp::WhereNot => Path::WhereNot(lhs, rhs),
            BinOp::Union => Path::Union(lhs, rhs),
            BinOp::Intersect => Path::Intersect(lhs, rhs),
        });
    }

    /// Shift/reduce emulation of the PLY grammar (see the module docs).
    fn expr(&mut self) -> Result<Path, ParseError> {
        let mut operands: Vec<Path> = vec![self.primary()?];
        let mut ops: Vec<(u8, BinOp)> = Vec::new();
        loop {
            if self.next_is_lit('[') {
                // `[` has no precedence: reduce everything pending, then wrap.
                while let Some((_, op)) = ops.pop() {
                    Self::reduce(&mut operands, op);
                }
                self.pos += 1;
                let selector = self.bracket()?;
                let target = operands.pop().expect("operand");
                operands.push(Path::Child(Box::new(target), Box::new(selector)));
                continue;
            }
            let Some((prec, op)) = self.binop_precedence() else {
                break;
            };
            while ops.last().is_some_and(|(top, _)| *top >= prec) {
                let (_, top_op) = ops.pop().expect("operator");
                Self::reduce(&mut operands, top_op);
            }
            self.pos += 1;
            ops.push((prec, op));
            operands.push(self.primary()?);
        }
        while let Some((_, op)) = ops.pop() {
            Self::reduce(&mut operands, op);
        }
        Ok(operands.pop().expect("expression"))
    }

    fn primary(&mut self) -> Result<Path, ParseError> {
        let Some(token) = self.peek().cloned() else {
            return Err(self.error_here());
        };
        match token.tok {
            Tok::Lit('$') => {
                self.pos += 1;
                Ok(Path::Root)
            }
            Tok::Lit('*') => {
                self.pos += 1;
                Ok(Path::Fields(vec!["*".to_owned()]))
            }
            Tok::Number { canon, .. } => {
                self.pos += 1;
                Ok(Path::Fields(vec![canon]))
            }
            Tok::Id { .. } => {
                let mut names = Vec::new();
                loop {
                    match self.peek().map(|t| &t.tok) {
                        Some(Tok::Id { value, .. }) => {
                            names.push(value.clone());
                            self.pos += 1;
                        }
                        _ => return Err(self.error_here()),
                    }
                    if self.next_is_lit(',') {
                        self.pos += 1;
                    } else {
                        break;
                    }
                }
                Ok(Path::Fields(names))
            }
            Tok::Named(name) => match name.as_str() {
                "this" => {
                    self.pos += 1;
                    Ok(Path::This)
                }
                "parent" => {
                    self.pos += 1;
                    Ok(Path::Parent)
                }
                _ => Err(ParseError::parser(format!(
                    "Unknown named operator `{name}` at {}:{}",
                    token.line, token.col
                ))),
            },
            Tok::Lit('[') => {
                self.pos += 1;
                self.bracket()
            }
            Tok::Lit('(') => {
                self.pos += 1;
                let inner = self.expr()?;
                self.expect_lit(')')?;
                Ok(inner)
            }
            _ => Err(self.error_here()),
        }
    }

    /// Parse the inside of `[...]` (the opening bracket is already consumed).
    fn bracket(&mut self) -> Result<Path, ParseError> {
        let node = if self.next_is_lit('*') {
            // `[*]` is the all-items slice.
            self.pos += 1;
            Path::Slice {
                start: None,
                end: None,
                step: None,
            }
        } else if matches!(self.peek().map(|t| &t.tok), Some(Tok::Id { .. })) {
            let mut names = Vec::new();
            loop {
                match self.peek().map(|t| &t.tok) {
                    Some(Tok::Id { value, .. }) => {
                        names.push(value.clone());
                        self.pos += 1;
                    }
                    _ => return Err(self.error_here()),
                }
                if self.next_is_lit(',') {
                    self.pos += 1;
                } else {
                    break;
                }
            }
            Path::Fields(names)
        } else {
            let first = self.maybe_int();
            if self.next_is_lit(':') {
                self.pos += 1;
                let end = self.maybe_int();
                let step = if self.next_is_lit(':') {
                    self.pos += 1;
                    self.maybe_int()
                } else {
                    None
                };
                Path::Slice {
                    start: first,
                    end,
                    step,
                }
            } else {
                let Some(first) = first else {
                    return Err(self.error_here());
                };
                let mut indices = vec![first];
                while self.next_is_lit(',') {
                    self.pos += 1;
                    match self.maybe_int() {
                        Some(i) => indices.push(i),
                        None => return Err(self.error_here()),
                    }
                }
                Path::Index(indices)
            }
        };
        self.expect_lit(']')?;
        Ok(node)
    }

    fn maybe_int(&mut self) -> Option<i64> {
        if let Some(Token {
            tok: Tok::Number { value, .. },
            ..
        }) = self.peek()
        {
            let v = *value;
            self.pos += 1;
            Some(v)
        } else {
            None
        }
    }
}

enum BinOp {
    Child,
    Descendants,
    Where,
    WhereNot,
    Union,
    Intersect,
}

/// Parse a JSONPath expression (jsonpath-ng 1.16 grammar).
pub fn parse(src: &str) -> Result<Path, ParseError> {
    let toks = tokenize(src)?;
    let mut p = P { toks, pos: 0 };
    let path = p.expr()?;
    if p.pos != p.toks.len() {
        return Err(p.error_here());
    }
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(s: &str) -> Path {
        parse(s).unwrap_or_else(|e| panic!("{s}: {e}"))
    }

    fn fields(names: &[&str]) -> Path {
        Path::Fields(names.iter().map(|s| (*s).to_owned()).collect())
    }

    #[test]
    fn dotted_chain_is_left_associative() {
        assert_eq!(
            p("$.a.b"),
            Path::Child(
                Box::new(Path::Child(Box::new(Path::Root), Box::new(fields(&["a"])))),
                Box::new(fields(&["b"]))
            )
        );
    }

    #[test]
    fn bracket_applies_to_whole_left_expression() {
        // `$..b[0]` is `($..b)[0]` (PLY reduces before shifting `[`).
        assert_eq!(
            p("$..b[0]"),
            Path::Child(
                Box::new(Path::Descendants(
                    Box::new(Path::Root),
                    Box::new(fields(&["b"]))
                )),
                Box::new(Path::Index(vec![0]))
            )
        );
        // `a|b[0]` is `(a|b)[0]`.
        assert_eq!(
            p("a|b[0]"),
            Path::Child(
                Box::new(Path::Union(
                    Box::new(fields(&["a"])),
                    Box::new(fields(&["b"]))
                )),
                Box::new(Path::Index(vec![0]))
            )
        );
        // A bracket in operand position is a primary of its own.
        assert_eq!(
            p("a.[0]"),
            Path::Child(Box::new(fields(&["a"])), Box::new(Path::Index(vec![0])))
        );
    }

    #[test]
    fn union_binds_tighter_than_child() {
        assert_eq!(
            p("a.b|c"),
            Path::Child(
                Box::new(fields(&["a"])),
                Box::new(Path::Union(
                    Box::new(fields(&["b"])),
                    Box::new(fields(&["c"]))
                ))
            )
        );
    }

    #[test]
    fn selectors() {
        assert_eq!(
            p("$[*]"),
            Path::Child(
                Box::new(Path::Root),
                Box::new(Path::Slice {
                    start: None,
                    end: None,
                    step: None
                })
            )
        );
        assert_eq!(
            p("$.*"),
            Path::Child(Box::new(Path::Root), Box::new(fields(&["*"])))
        );
        assert_eq!(
            p("$[1:5:2]"),
            Path::Child(
                Box::new(Path::Root),
                Box::new(Path::Slice {
                    start: Some(1),
                    end: Some(5),
                    step: Some(2)
                })
            )
        );
        assert_eq!(
            p("a.0"),
            Path::Child(Box::new(fields(&["a"])), Box::new(fields(&["0"])))
        );
        assert_eq!(
            p("$['a','b']"),
            Path::Child(Box::new(Path::Root), Box::new(fields(&["a", "b"])))
        );
        assert_eq!(p("`this`"), Path::This);
    }

    #[test]
    fn rejects_invalid_expressions() {
        for bad in [
            "",
            "$.",
            ".a",
            "a b",
            "$[",
            "$[]",
            "$['a',0]",
            "$.where",
            "`foo`",
            "$[a:b]",
            "a..",
            "$.a[?(@.b==1)]",
        ] {
            assert!(parse(bad).is_err(), "{bad:?} should be rejected");
        }
    }
}

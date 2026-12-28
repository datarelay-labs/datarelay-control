//! Immutable expression tree produced by the parser.

use std::sync::Arc;

use crate::regex::JRegex;
use crate::signature::Signature;
use crate::value::Num;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum BinOp {
    Add,
    Sub,
    Mul,
    Div,
    Mod,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    Concat,
    Range,
    And,
    Or,
    In,
}

impl BinOp {
    pub fn from_str(op: &str) -> Option<Self> {
        Some(match op {
            "+" => Self::Add,
            "-" => Self::Sub,
            "*" => Self::Mul,
            "/" => Self::Div,
            "%" => Self::Mod,
            "=" => Self::Eq,
            "!=" => Self::Ne,
            "<" => Self::Lt,
            "<=" => Self::Le,
            ">" => Self::Gt,
            ">=" => Self::Ge,
            "&" => Self::Concat,
            ".." => Self::Range,
            "and" => Self::And,
            "or" => Self::Or,
            "in" => Self::In,
            _ => return None,
        })
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Add => "+",
            Self::Sub => "-",
            Self::Mul => "*",
            Self::Div => "/",
            Self::Mod => "%",
            Self::Eq => "=",
            Self::Ne => "!=",
            Self::Lt => "<",
            Self::Le => "<=",
            Self::Gt => ">",
            Self::Ge => ">=",
            Self::Concat => "&",
            Self::Range => "..",
            Self::And => "and",
            Self::Or => "or",
            Self::In => "in",
        }
    }
}

#[derive(Debug)]
pub(crate) enum Stage {
    Filter { expr: Arc<Node> },
    Index { name: String },
}

#[derive(Debug)]
pub(crate) struct Group {
    pub pairs: Vec<(Arc<Node>, Arc<Node>)>,
    pub position: i64,
}

#[derive(Debug)]
pub(crate) struct SortTerm {
    pub descending: bool,
    pub expression: Arc<Node>,
}

#[derive(Debug)]
pub(crate) enum Kind {
    Path(Vec<Arc<Node>>),
    Binary {
        op: BinOp,
        lhs: Arc<Node>,
        rhs: Arc<Node>,
    },
    /// Unary minus.
    Negate(Arc<Node>),
    /// Array constructor.
    Array(Vec<Arc<Node>>),
    /// Object constructor.
    Object(Vec<(Arc<Node>, Arc<Node>)>),
    Name(String),
    Str(Arc<str>),
    Num(Num),
    Bool(bool),
    Null,
    Wildcard,
    Descendant,
    Parent {
        label: String,
    },
    Condition {
        condition: Arc<Node>,
        then: Arc<Node>,
        otherwise: Option<Arc<Node>>,
    },
    Block(Vec<Arc<Node>>),
    Bind {
        name: String,
        rhs: Arc<Node>,
    },
    Regex(Arc<JRegex>),
    Function {
        procedure: Arc<Node>,
        args: Vec<Arc<Node>>,
    },
    Partial {
        procedure: Arc<Node>,
        args: Vec<Arc<Node>>,
    },
    Variable(String),
    Lambda {
        params: Vec<String>,
        signature: Option<Arc<Signature>>,
        body: Arc<Node>,
        thunk: bool,
    },
    Apply {
        lhs: Arc<Node>,
        rhs: Arc<Node>,
    },
    Transform {
        pattern: Arc<Node>,
        update: Arc<Node>,
        delete: Option<Arc<Node>>,
    },
    Sort(Vec<SortTerm>),
    /// `?` placeholder argument of a partial application.
    Placeholder,
}

#[derive(Debug)]
pub(crate) struct Node {
    pub kind: Kind,
    pub position: i64,
    /// `str(symbol.value)` when the value is not `None`.
    pub value: Option<String>,
    pub keep_array: bool,
    pub predicate: Option<Vec<Arc<Node>>>,
    pub stages: Option<Vec<Stage>>,
    pub group: Option<Group>,
    pub focus: Option<String>,
    pub index: Option<String>,
    pub tuple: bool,
    pub ancestor: Option<String>,
    pub consarray: bool,
    pub keep_singleton_array: bool,
}

impl Node {
    pub fn is_path(&self) -> bool {
        matches!(self.kind, Kind::Path(_))
    }
}

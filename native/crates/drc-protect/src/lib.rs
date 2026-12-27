//! Sensitive data detection and field protection for the Data Relay Control data plane.
//!
//! * [`detect`] scans enriched event batches for sensitive fields (field-name
//!   rules, PEM / payment card / email value patterns, false-positive policy).
//! * [`engine`] applies Protection rules (full mask, partial mask, keyed hash,
//!   identity-vault tokenization, field drop) to event batches in place.
//! * [`trace`] finds where a protected field ends up after a Transform.
//! * [`policy`] evaluates the payload conditions of AI policy rules.
//!
//! The Python control plane keeps rule resolution, key material, the identity
//! vault and persistence; everything that reads or rewrites payloads runs here.

#![forbid(unsafe_code)]

pub mod detect;
pub mod engine;
pub mod host;
pub mod modes;
pub mod path;
pub mod policy;
pub mod rules;
pub mod text;
pub mod trace;

pub use host::{HostScalar, HostTable};
pub use text::PyText;
